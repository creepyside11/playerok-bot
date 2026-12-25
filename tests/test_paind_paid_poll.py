"""Integration: native Playerok JSON -> poll -> plugin manager -> isolated DB/transport.

No actual account, credentials, orders or marketplace calls.
"""
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from shutil import copyfile
from uuid import uuid4

import pytest
import pytest_asyncio

from app import paind_tokens as pt
from app.db import init_db, make_engine, make_session_factory
from app.models import PlayerokAccount, TelegramUser
from app.plugin_system import PluginManager
from app.worker import WorkerManager
from playerokapi import parser
from playerokapi.enums import ItemDealDirections

class Cipher:
    def encrypt(self, key): return 'TEST-' + key[::-1]
    def decrypt(self, value): return value[5:][::-1]

@pytest_asyncio.fixture
async def sale(tmp_path, monkeypatch):
    eng = make_engine(f"sqlite+aiosqlite:///{tmp_path}/only-fixtures.db")
    await init_db(eng)
    db = make_session_factory(eng)
    seller, buyer, lot, did, cid = [str(uuid4()) for _ in range(5)]
    async with db() as session:
        session.add(TelegramUser(id=1005))
        await session.flush()
        acc = PlayerokAccount(tg_user_id=1005, username="fyr1ce-fixture", playerok_user_id=seller,
            cookies_encrypted="NOT_A_COOKIE", user_agent="fixture", worker_initialized=True)
        session.add(acc)
        await session.commit()
    folder = tmp_path / "plugins"
    folder.mkdir()
    copyfile(Path(__file__).resolve().parents[1] / "plugins/paind_tokens.py", folder / "paind_tokens.py")
    manager = PluginManager(db, folder)
    manager.load()
    cipher = Cipher()
    manager.set_cipher(cipher)
    await manager.set_enabled(acc.id, manager.plugins["paind_tokens"], True)
    async with db() as session:
        session.add(pt.PaindRule(account_id=acc.id, lot_id=lot, lot_title="Tokens", tokens=35_000_000,
            enabled=True, auto_sent=False, bound_at=pt.now()-timedelta(days=3)))
        await session.commit()
    api = NS(create=AsyncMock(return_value=("fixture-key-id","not-a-live-key",35_000_000)), topup=AsyncMock())
    monkeypatch.setattr(pt, "gateway", AsyncMock(return_value=api))

    full = {"id":did, "item":{"__typename":"MyItem","id":lot, "name":"Tokens","user":{"id":seller}},
            "user":{"id":buyer}, "direction":"OUT","status":"PAID","createdAt":pt.now().isoformat(),
            "isAutomated":False,"hasProblem":False}
    short = {**full, "chat":{"id":cid}}
    pm = {"id":cid, "type":"PM","participants":[{"id":seller},{"id":buyer}],"deals":[{"id":did}],
          "lastMessage":{"id":"fixture-pm-event","event":"ITEM_PAID","deal":{"id":did}}}
    ctx = NS(from_list=True)
    async def get_deals(*, direction, **kw):
        raw = [short] if ctx.from_list and direction == ItemDealDirections.OUT else []
        return parser.item_deal_list({"edges":[{"node":d} for d in raw]})
    client = NS(get_deals=get_deals,
        get_chats=AsyncMock(side_effect=lambda **kw: parser.chat_list({"edges":[{"node":pm}]})),
        get_my_reviews=AsyncMock(return_value=NS(reviews=[])),
        get_deal=AsyncMock(side_effect=lambda _did: parser.item_deal(full)),
        call=AsyncMock(side_effect=lambda method,chat_id: parser.chat(pm)
            if method == 'get_chat' and chat_id == cid else None),
        send_message=AsyncMock(return_value=NS(id='fixture-reply')))
    wm=WorkerManager(NS(send_message=AsyncMock()),db,NS(get_client=AsyncMock(return_value=client)),cipher,5,manager)
    ctx.__dict__.update(eng=eng, db=db, seller=seller, buyer=buyer, lot=lot, did=did, cid=cid,
                        acc=acc, wm=wm, api=api, full=full, short=short, pm=pm, client=client)
    try: yield ctx
    finally: await eng.dispose()

@pytest.mark.asyncio
@pytest.mark.parametrize('listing', [True,False])
async def test_exact_lot_missing_full_chat_issues_once(sale, listing):
    s=sale
    s.from_list=listing
    await s.wm._poll(s.acc)
    await s.wm._poll(s.acc)
    s.api.create.assert_awaited_once_with(s.seller,s.buyer,s.did,35_000_000)
    s.api.topup.assert_not_awaited()
    assert s.client.send_message.await_count==1 and s.client.send_message.await_args.args[0]==s.cid
    async with s.db() as session:
        receipt = await session.get(pt.PaindReceipt,(s.acc.id,s.did))
        assert (receipt.lot_id, receipt.chat_id, receipt.buyer_id, receipt.state)==(s.lot,s.cid,s.buyer,'delivered')

@pytest.mark.asyncio
@pytest.mark.parametrize('bad', [
    'other-participant','third-participant','different-linked-order','incoming','foreign-owner','native-auto',
    'disputed','returned','before-upgrade','before-binding','different-lot-same-name','short-buyer-conflict',
    'support-chat','untrusted-payment-text','native-auto-on-item','automation-unknown','problem-unknown'])
async def test_ambiguous_or_historical_does_not_issue(sale, bad):
    s=sale
    if bad=='other-participant': s.pm['participants'][1]['id']=str(uuid4())
    if bad=='third-participant': s.pm['participants'].append({'id':str(uuid4())})
    if bad=='different-linked-order':
        s.pm.update(deals=[{'id':str(uuid4())}], lastMessage=None)
    if bad=='incoming': s.full['direction']='IN'
    if bad=='foreign-owner': s.full['item']['user']['id']=str(uuid4())
    if bad=='native-auto': s.full['isAutomated']=True
    if bad=='native-auto-on-item': s.full['item']['isAutomated']=True
    if bad=='automation-unknown': del s.full['isAutomated']
    if bad=='problem-unknown': del s.full['hasProblem']
    if bad=='disputed': s.full['hasProblem']=True
    if bad=='returned': s.full['status']='ROLLED_BACK'
    if bad=='before-upgrade': s.full['createdAt']=(pt.now()-timedelta(days=1)).isoformat()
    if bad=='before-binding': s.full['createdAt']=(pt.now()-timedelta(days=5)).isoformat()
    if bad=='different-lot-same-name': s.short['item']={**s.full['item'],'id':str(uuid4())}
    if bad=='short-buyer-conflict': s.short['user']={'id':str(uuid4())}
    if bad=='support-chat': s.pm['type']='SUPPORT'
    if bad=='untrusted-payment-text':
        s.pm['deals']=[]
        s.pm['lastMessage']={'id':'fixture-text', 'user':{'id':s.buyer},'text':'{{ITEM_PAID}}','deal':{'id':s.did}}
    await s.wm._poll(s.acc)
    assert s.api.create.await_count == s.api.topup.await_count == s.client.send_message.await_count == 0
    async with s.db() as session:
        assert await session.get(pt.PaindReceipt, (s.acc.id,s.did)) is None

@pytest.mark.asyncio
async def test_complete_native_detail_does_not_need_chat_lookup(sale):
    s=sale
    s.full['chat']={'id':s.cid}
    await s.wm._poll(s.acc)
    s.client.call.assert_not_awaited()
    s.api.create.assert_awaited_once()

@pytest.mark.asyncio
async def test_authenticated_event_link_valid_even_if_deals_unprojected(sale):
    s=sale
    del s.pm['deals']
    await s.wm._poll(s.acc)
    s.api.create.assert_awaited_once()

@pytest.mark.asyncio
async def test_epoch_survives_restart(sale):
    async with sale.db() as session:
        t = (await session.get(pt.PaindRecoveryEpoch,pt._CHAT_RECOVERY)).started_at
    await init_db(sale.eng)
    async with sale.db() as session:
        assert (await session.get(pt.PaindRecoveryEpoch,pt._CHAT_RECOVERY)).started_at == t

def test_detail_query_provides_guard_fields_for_partial_recovery():
    from playerokapi.misc import DEAL_READ_QUERIES
    assert all('hasProblem' in query and 'rawPrice isAutomated' in query for query in DEAL_READ_QUERIES.values())

@pytest.mark.asyncio
async def test_item_automation_negative_from_fallback_projection(sale):
    del sale.full['isAutomated']
    sale.full['item']['isAutomated']=False
    await sale.wm._poll(sale.acc)
    sale.api.create.assert_awaited_once()
