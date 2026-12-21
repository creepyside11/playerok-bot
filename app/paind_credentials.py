"""Owner-scoped Paind credentials, write-only in the UI."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time

import httpx
from sqlalchemy import BigInteger, Boolean, String, Text, select, update
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, PlayerokAccount, TelegramUser
from .paind_tokens import SITE, Gateway, PaindError, _insert, scope_col

TTL = 180


class PaindCredential(Base):
    __tablename__ = 'paind_playerok_credentials'
    account_id = scope_col()
    encrypted_value: Mapped[str] = mapped_column(Text)


class PaindConnectAttempt(Base):
    __tablename__ = 'paind_playerok_connect_attempts'
    account_id = scope_col()
    nonce_hash: Mapped[str] = mapped_column(String(64))
    owner: Mapped[int] = mapped_column(BigInteger)
    expires: Mapped[int] = mapped_column(BigInteger)
    consumed: Mapped[bool] = mapped_column(Boolean)


class ConnectError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def _env(account_id):
    try:
        entry = json.loads(os.getenv('PAIND_PLAYEROK_ACCOUNTS', '{}')).get(str(account_id), {})
        if not isinstance(entry, dict):
            raise ValueError()
        return entry
    except (AttributeError, ValueError, TypeError):
        raise PaindError('Invalid Paind backend configuration') from None


def _base(account_id):
    return Gateway(_env(account_id).get('base_url', SITE), 'configuration-check').base


async def load_gateway(ctx):
    try:
        account_id = ctx.account.id
        base = _base(account_id)
        async with ctx.db() as session:
            record = await session.get(PaindCredential, account_id)
        if record is None:
            return Gateway(base, _env(account_id).get('admin_token'))
        data = json.loads(ctx.cipher.decrypt(record.encrypted_value))
        if (data.get('account') != str(account_id) or data.get('seller') != ctx.account.playerok_user_id
                or data.get('base') != base):
            raise ValueError()
        return Gateway(base, data['token'])
    except Exception:
        raise PaindError('Missing or unreadable Paind configuration') from None


async def verify_token(base, token):
    """Look up a random nonexistent ID without retrieving buyer records or making changes."""
    probe = 'playerok_connection_probe_' + secrets.token_hex(18)
    try:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=8) as client:
            async with client.stream('POST', base + '/api/admin/keys/lookup',
                                     headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'},
                                     json={'key': probe}) as response:
                if response.status_code in (401, 403):
                    raise ConnectError('Paind Tokens отклонил токен. Прежняя настройка не изменена.', 400)
                if response.status_code != 404 or response.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
                    raise ValueError()
                content = bytearray()
                async for part in response.aiter_bytes():
                    if len(content) + len(part) > 4096:
                        raise ValueError()
                    content.extend(part)
                data = json.loads(content)
                if data.get('found') is not False or not isinstance(data.get('error'), str) or data.get('suggestions') != []:
                    raise ValueError()
    except ConnectError:
        raise
    except Exception:
        raise ConnectError('Paind Tokens не подтвердил подключение. Прежняя настройка не изменена.', 502) from None


def _digest(nonce):
    if not isinstance(nonce, str) or re.fullmatch(r'[A-Za-z0-9_-]{32}', nonce) is None:
        raise ConnectError('Форма устарела. Откройте её заново.')
    return hashlib.sha256(nonce.encode('ascii')).hexdigest()


async def _active_owner(session, aid, owner):
    profile = await session.scalar(select(TelegramUser).where(TelegramUser.id == owner).with_for_update())
    actual = await session.scalar(select(PlayerokAccount).where(
        PlayerokAccount.id == aid, PlayerokAccount.tg_user_id == owner,
    ).with_for_update())
    if profile is None or actual is None or profile.active_account_id != aid:
        raise ConnectError('Выберите этот аккаунт Playerok и откройте форму заново.', 403)
    return actual


async def begin_connect(db, aid, owner):
    nonce = secrets.token_urlsafe(24)
    async with db.begin() as s:
        actual = await _active_owner(s, aid, owner)
        attempt = {'nonce_hash': _digest(nonce), 'owner': owner, 'expires': int(time.time()) + TTL, 'consumed': False}
        await s.execute(_insert(s, PaindConnectAttempt).values(account_id=aid, **attempt)
                        .on_conflict_do_update(index_elements=['account_id'], set_=attempt))
        saved = bool(await s.get(PaindCredential, aid)) or bool(_env(aid).get('admin_token'))
        return {'nonce': nonce, 'account': actual.username, 'configured': saved}


def _attempt(aid, owner, digest):
    return (PaindConnectAttempt.account_id == aid, PaindConnectAttempt.owner == owner,
            PaindConnectAttempt.nonce_hash == digest, PaindConnectAttempt.expires > int(time.time()))


async def cancel_connect(db, aid, owner, nonce):
    digest = _digest(nonce)
    async with db.begin() as s:
        await _active_owner(s, aid, owner)
        await s.execute(update(PaindConnectAttempt).where(*_attempt(aid, owner, digest)).values(expires=0))


async def save_token(db, cipher, aid, owner, nonce, token):
    digest = _digest(nonce)
    if not isinstance(token, str) or re.fullmatch(r'[!-~]{8,512}', token) is None:
        raise ConnectError('Вставьте только токен, без пробелов, ссылки или подписи.', 400)
    if cipher is None:
        raise ConnectError('Хранилище шифрования недоступно. Прежняя настройка не изменена.', 503)
    base = _base(aid)
    async with db.begin() as s:
        account = await _active_owner(s, aid, owner)
        claim = await s.execute(update(PaindConnectAttempt).where(
            *_attempt(aid, owner, digest), PaindConnectAttempt.consumed.is_(False),
        ).values(consumed=True))
        if claim.rowcount != 1:
            raise ConnectError('Форма устарела или уже использована. Откройте её заново.')
        seller_id = account.playerok_user_id
    await verify_token(base, token)
    async with db.begin() as s:
        account = await _active_owner(s, aid, owner)
        claim = await s.scalar(select(PaindConnectAttempt.account_id).where(
            *_attempt(aid, owner, digest), PaindConnectAttempt.consumed.is_(True),
        ).with_for_update())
        if claim is None or account.playerok_user_id != seller_id or base != _base(aid):
            raise ConnectError('Форма устарела или была закрыта. Прежняя настройка не изменена.')
        payload = json.dumps({'account': str(aid), 'seller': seller_id, 'base': base, 'token': token})
        encrypted = cipher.encrypt(payload)
        if not encrypted or encrypted == payload:
            raise ConnectError('Не удалось зашифровать токен. Прежняя настройка не изменена.', 503)
        await s.execute(_insert(s, PaindCredential).values(account_id=aid, encrypted_value=encrypted)
                        .on_conflict_do_update(index_elements=['account_id'], set_={'encrypted_value': encrypted}))
