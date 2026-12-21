import json
from types import SimpleNamespace as NS

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import paind_credentials as pc
from app.crypto import SecretCipher
from app.db import init_db, make_engine, make_session_factory
from app.miniapp import MiniApp
from app.models import PlayerokAccount, TelegramUser
from app.plugin_system import PluginManager
from test_miniapp import TOKEN, authorize


@pytest.mark.asyncio
async def test_paind_connect_signed_form(tmp_path, monkeypatch, caplog):
    url = f'sqlite+aiosqlite:///{tmp_path}/rotation.db'
    old, valid, invalid = 'legacy_fixture_123', 'valid_fixture_123', 'bad_fixture_123'
    engine = make_engine(url)
    try:
        await init_db(engine)
        db = make_session_factory(engine)
        async with db.begin() as s:
            one, two = TelegramUser(id=101), TelegramUser(id=102)
            s.add_all([one, two])
            await s.flush()

            def seller(uid, name):
                return PlayerokAccount(tg_user_id=uid, playerok_user_id=name, username=name,
                                       cookies_encrypted='faker', user_agent='test')

            own, alt, other = seller(101, 'owner-lot'), seller(101, 'alt-lot'), seller(102, 'foreign-lot')
            s.add_all([own, alt, other])
            await s.flush()
            one.active_account_id, two.active_account_id = own.id, other.id
        monkeypatch.setenv('PAIND_PLAYEROK_ACCOUNTS', json.dumps({str(own.id): {
            'base_url': 'https://api.example.invalid', 'admin_token': old,
        }}))
        plugin = PluginManager(db)
        plugin.load()
        plugin.set_cipher(SecretCipher(TOKEN))
        ctx = NS(db=db, cipher=plugin.cipher, account=own)
        assert (await pc.load_gateway(ctx)).token == old
        requested = []

        async def verify(base, token):
            requested.append((base, token))
            if token == invalid:
                raise pc.ConnectError('Paind Tokens отклонил токен.', 400)

        monkeypatch.setattr(pc, 'verify_token', verify)
        async with TestClient(TestServer(MiniApp(db, NS(), plugin, TOKEN).create_app())) as client:
            page = await client.get(f'/paind-connect?account={own.id}')
            assert page.status == 200 and 'type="password"' in await page.text()
            assert page.headers['Cache-Control'] == 'no-store'
            assert "form-action 'none'" in page.headers['Content-Security-Policy']

            def endpoint(a):
                return f'/api/accounts/{a.id}/paind-connect'

            async def submit(action, a=own, uid=101, **fields):
                resp = await client.post(endpoint(a), headers=authorize(uid), json={'action': action, **fields})
                blob = await resp.text()
                assert not any(token in blob for token in (old, valid, invalid))
                return resp.status, json.loads(blob)

            async def new_nonce():
                code, payload = await submit('begin')
                assert code == 200 and payload['configured'] is True
                return payload['nonce']

            assert (await client.post(endpoint(own), json={'action': 'begin'})).status == 401
            assert (await submit('begin', other))[0] == 404
            assert (await submit('begin', alt))[0] == 403
            nonce = await new_nonce()
            assert (await submit('save', uid=102, nonce=nonce, token=valid))[0] == 404
            assert (await submit('save', nonce=nonce, token=valid, base_url='https://invalid.invalid'))[0] == 400
            assert not requested
            assert (await submit('save', nonce=nonce, token=invalid))[0] == 400
            assert (await pc.load_gateway(ctx)).token == old
            assert (await submit('save', nonce=nonce, token=valid))[0] == 409
            nonce = await new_nonce()
            assert (await submit('cancel', nonce=nonce))[0] == 200
            assert (await submit('save', nonce=nonce, token=valid))[0] == 409
            nonce = await new_nonce()
            async with db.begin() as s:
                (await s.get(TelegramUser, 101)).active_account_id = alt.id
            assert (await submit('save', nonce=nonce, token=valid))[0] == 403
            async with db.begin() as s:
                (await s.get(TelegramUser, 101)).active_account_id = own.id
            nonce = await new_nonce()
            async with db.begin() as s:
                (await s.get(pc.PaindConnectAttempt, own.id)).expires = 0
            assert (await submit('save', nonce=nonce, token=valid))[0] == 409
            nonce = await new_nonce()
            assert (await submit('save', nonce=nonce, token=valid))[0] == 200
            assert (await submit('save', nonce=nonce, token=valid))[0] == 409
            nonce = await new_nonce()
            assert (await submit('save', nonce=nonce, token=invalid))[0] == 400
            assert (await pc.load_gateway(ctx)).token == valid
        assert requested == [('https://api.example.invalid', t) for t in (invalid, valid, invalid)]
        async with db() as s:
            encrypted = (await s.get(pc.PaindCredential, own.id)).encrypted_value
            assert valid not in encrypted and await s.get(pc.PaindCredential, other.id) is None
        await engine.dispose()
        engine = make_engine(url)
        db = make_session_factory(engine)
        restarted = NS(db=db, cipher=SecretCipher(TOKEN), account=own)
        assert (await pc.load_gateway(restarted)).token == valid
        with pytest.raises(pc.PaindError):
            await pc.load_gateway(NS(db=db, cipher=SecretCipher('different_bot_id'), account=own))
        monkeypatch.setenv('PAIND_PLAYEROK_ACCOUNTS', json.dumps({str(own.id): {
            'base_url': 'https://new.example.invalid', 'admin_token': old,
        }}))
        with pytest.raises(pc.PaindError):
            await pc.load_gateway(restarted)
        assert not any(token in caplog.text for token in (old, valid, invalid))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_backend_check_requires_authenticated_lookup_result(monkeypatch):
    responses = iter([
        (401, {'error': {'code': 'invalid_admin_token'}}, {}),
        (302, {}, {'Location': 'https://lookalike.invalid'}),
        (404, {'error': 'unknown route', 'path': '/api/admin/keys/lookup'}, {}),
        (404, {'found': False, 'error': 'Ключ не найден.', 'suggestions': []}, {}),
    ])
    calls = []

    async def backend(req):
        calls.append(str(req.url))
        assert req.headers['Authorization'] == 'Bearer test-token'
        assert req.method == 'POST' and 'playerok_connection_probe_' in json.loads(req.content)['key']
        status, content, headers = next(responses)
        return httpx.Response(status, json=content, headers=headers)

    client = httpx.AsyncClient
    monkeypatch.setattr(pc.httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(backend), **kw))
    for status in (400, 502, 502):
        with pytest.raises(pc.ConnectError) as err:
            await pc.verify_token('https://api.example.invalid', 'test-token')
        assert err.value.status == status
    await pc.verify_token('https://api.example.invalid', 'test-token')
    assert calls == ['https://api.example.invalid/api/admin/keys/lookup'] * 4
