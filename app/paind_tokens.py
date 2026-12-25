"""Playerok paid-deal delivery for Paind Tokens."""
from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, String, Text, Uuid, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base
from playerokapi.enums import ChatMessageEvents, ChatTypes, ItemDealDirections, ItemDealStatuses

log = logging.getLogger(__name__)
LIMIT = 2 ** 53 - 1
PACK_LIMIT = 10 ** 12
SITE = 'https://paindtokens.top'


def now():
    return datetime.now(timezone.utc)


def scope_col():
    return mapped_column(Uuid(as_uuid=True), ForeignKey('playerok_accounts.id', ondelete='CASCADE'), primary_key=True)


class PaindRule(Base):
    __tablename__ = 'paind_playerok_rules'
    account_id = scope_col()
    lot_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    lot_title: Mapped[str] = mapped_column(String(256))
    tokens: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_sent: Mapped[bool] = mapped_column(Boolean, default=True)
    bound_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class PaindRecoveryEpoch(Base):
    """Start of opt-in recovery semantics. Never reconsider pre-upgrade sales."""
    __tablename__ = 'paind_recovery_epochs'
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


_CHAT_RECOVERY = 'verified_chat_v1'


async def init_recovery_epoch(conn):
    dialect = conn.dialect.name
    insert = {'sqlite': sqlite_insert, 'postgresql': pg_insert}[dialect]
    await conn.execute(insert(PaindRecoveryEpoch).values(name=_CHAT_RECOVERY, started_at=now())
                       .on_conflict_do_nothing(index_elements=['name']))


class PaindWallet(Base):
    __tablename__ = 'paind_playerok_wallets'
    account_id = scope_col()
    buyer_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    key_id: Mapped[str | None] = mapped_column(String(128))
    encrypted_key: Mapped[str | None] = mapped_column(Text)
    busy: Mapped[str | None] = mapped_column(String(128))


class PaindReceipt(Base):
    __tablename__ = 'paind_playerok_receipts'
    account_id = scope_col()
    deal_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    buyer_id: Mapped[str] = mapped_column(String(128))
    lot_id: Mapped[str] = mapped_column(String(128))
    chat_id: Mapped[str] = mapped_column(String(128))
    tokens: Mapped[int] = mapped_column(BigInteger)
    topup: Mapped[bool] = mapped_column(Boolean)
    auto_sent: Mapped[bool] = mapped_column(Boolean)
    balance: Mapped[int | None] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(32))


class PaindError(Exception):
    pass


def ident(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value) else ''


def number(value, minimum=0):
    if type(value) is not int or not minimum <= value <= LIMIT:
        raise PaindError('Invalid token count')
    return value


class Gateway:
    def __init__(self, base_url, token):
        url = urlsplit(base_url)
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment or not token:
            raise PaindError('Invalid Paind backend configuration')
        self.base, self.token = base_url.rstrip('/'), token

    async def request(self, method, path, **body):
        try:
            async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=15) as client:
                resp = await client.request(method, self.base + path, headers={'Authorization': 'Bearer ' + self.token}, json=body)
                resp.raise_for_status()
                return resp.json()
        except Exception:
            raise PaindError('Paind request not confirmed') from None

    async def create(self, seller, buyer, deal, amount):
        result = await self.request('POST', '/api/admin/keys', label=f'Playerok {seller}:{buyer}'[:80], balance=amount, note=f'Playerok deal {deal}')
        obj = result['key']
        kid, key, bal = ident(obj.get('id')), obj.get('key'), number(obj['balance'])
        if not kid or not isinstance(key, str) or not re.fullmatch(r'[^\s\x00-\x1f\x7f]{8,512}', key) or bal != amount:
            raise PaindError('Unconfirmed issue')
        return kid, key, bal

    async def topup(self, kid, key, amount):
        if not ident(kid) or not key:
            raise PaindError('Invalid stored wallet')
        found = await self.request('POST', '/api/admin/keys/lookup', key=key)
        obj = found.get('key') or {}
        ids = [str(x) for x in (obj.get('id'), found.get('key_id'), found.get('id')) if x is not None]
        if (found.get('found') is not True or found.get('matchedBy', 'key') != 'key' or not ids or any(x != kid for x in ids) or obj.get('key', key) != key
                or obj.get('disabled') is True or obj.get('active') is False or found.get('active') is False):
            raise PaindError('Wallet mismatch')
        number(number(obj.get('balance', found.get('balance'))) + amount)
        obj = (await self.request('PATCH', '/api/admin/keys/' + kid, delta=amount))['key']
        if obj.get('id') != kid:
            raise PaindError('Unconfirmed recipient')
        return number(obj['balance'])


async def gateway(ctx):
    from .paind_credentials import load_gateway
    return await load_gateway(ctx)


def _get_id(obj):
    return ident(getattr(obj, 'id', None))


def _fresh(created, bound):
    if isinstance(created, str):
        try:
            created = datetime.fromisoformat(created.replace('Z', '+00:00'))
        except ValueError:
            return False
    if not isinstance(created, datetime) or created.tzinfo is None or bound is None:
        return False
    if bound.tzinfo is None:
        bound = bound.replace(tzinfo=timezone.utc)
    return created >= bound


def _fmt(value):
    return f'{value:,}'.replace(',', ' ')


def customer_text(topup, amount, balance, key=None):
    if topup:
        return (f'✅ Paind Tokens · Баланс пополнен\n\nЗачислено: {_fmt(amount)} токенов\nНовый баланс: {_fmt(balance)} токенов\n\n'
                f'Ваш API-ключ остался прежним.\nБаланс и модели: {SITE}\nЕсли нужна помощь, напишите в этот чат.')
    if not key:
        raise PaindError('Missing delivery key')
    return (f'✦ Paind Tokens · Ключ готов\n\n🔑 Ваш API-ключ:\n{key}\n\n💳 На балансе: {_fmt(balance)} токенов\n\n'
            f'Модели и инструкция: {SITE}\nЕсли нужна помощь, напишите в этот чат.')


async def _notify(ctx, did, reason):
    try:
        await ctx.notify(f'⚠️ <b>Paind Tokens</b> · Сделка <code>{html.escape(did)}</code>\n{reason}')
    except Exception:
        log.warning('Paind: seller notice unavailable')


def _insert(session, model):
    dialect = session.get_bind().dialect.name
    if dialect == 'sqlite':
        return sqlite_insert(model)
    if dialect == 'postgresql':
        return pg_insert(model)
    raise PaindError('Unsupported DB')


async def _reserve(ctx, did, bid, lid, cid, amount, created):
    a = ctx.account.id
    async with ctx.db() as session:
        async with session.begin():
            rule = await session.scalar(select(PaindRule).where(
                PaindRule.account_id == a, PaindRule.lot_id == lid
            ).with_for_update())
            if not rule or not rule.enabled or rule.tokens != amount or not _fresh(created, rule.bound_at):
                return None
            autosent = rule.auto_sent
            await session.execute(_insert(session, PaindWallet).values(account_id=a, buyer_id=bid).on_conflict_do_nothing(index_elements=['account_id','buyer_id']))
            asked = await session.execute(update(PaindWallet).where(
                PaindWallet.account_id == a, PaindWallet.buyer_id == bid, PaindWallet.busy.is_(None)
            ).values(busy=did))
            if asked.rowcount != 1:
                return None
            w = await session.get(PaindWallet, (a, bid))
            topup = bool(w.key_id)
            if topup != bool(w.encrypted_key):
                raise PaindError('Incomplete wallet')
            ins = await session.execute(_insert(session, PaindReceipt).values(
                account_id=a, deal_id=did, buyer_id=bid, lot_id=lid, chat_id=cid, tokens=amount,
                auto_sent=autosent, topup=topup, state='applying'
            ).on_conflict_do_nothing(index_elements=['account_id','deal_id']))
            if ins.rowcount != 1:
                w.busy = None
                return None
            return topup, w.key_id, w.encrypted_key


async def _state(ctx, did, old, new):
    async with ctx.db() as session:
        q = await session.execute(update(PaindReceipt).where(
            PaindReceipt.account_id == ctx.account.id, PaindReceipt.deal_id == did, PaindReceipt.state == old
        ).values(state=new))
        await session.commit()
        return q.rowcount == 1


async def _notice(ctx, did):
    # Only an unattempted notice may be resumed.
    a = ctx.account.id
    async with ctx.db() as session:
        r = await session.get(PaindReceipt, (a, did))
        if r is None or r.state != 'ready':
            return
        w = await session.get(PaindWallet, (a, r.buyer_id))
        if not w or w.busy != did:
            return
        key = None if r.topup else ctx.cipher.decrypt(w.encrypted_key)
        text = customer_text(r.topup, r.tokens, r.balance, key)
        chat, bid, sent = r.chat_id, r.buyer_id, r.auto_sent
    if not await _state(ctx, did, 'ready', 'sending'):
        return
    try:
        reply = await ctx.send_chat(chat, text)
        if not _get_id(reply):
            raise PaindError('Unconfirmed message')
    except Exception:
        await _state(ctx, did, 'sending', 'check_notice')
        await _notify(ctx, did, 'Начисление сохранено. Доставка сообщения не подтверждена; проверьте чат. Повтора не будет.')
        return
    async with ctx.db() as session:
        async with session.begin():
            r = await session.get(PaindReceipt, (a, did))
            w = await session.get(PaindWallet, (a, bid))
            if r.state != 'sending' or w.busy != did:
                raise PaindError('Settlement changed')
            w.busy = None
            r.state = 'marking_sent' if sent else 'delivered'
    if sent:
        try:
            reply = await ctx.update_deal(did, ItemDealStatuses.SENT)
            if _get_id(reply) != did or getattr(reply, 'status', None) != ItemDealStatuses.SENT:
                raise PaindError('Unconfirmed status')
        except Exception:
            await _state(ctx, did, 'marking_sent', 'check_status')
            await _notify(ctx, did, 'Покупатель получил сообщение. Статус SENT не подтверждён; проверьте сделку. Повторно начислять не надо.')
        else:
            await _state(ctx, did, 'marking_sent', 'delivered')


async def _verified_missing_chat(ctx, short, full, seller, bid, owner):
    # The worker may attach a chat from the sale list or from a chat event. Its
    # ID alone is not delivery authority: read that PM under the same account.
    cid = _get_id(getattr(short, 'chat', None))
    did, lid = _get_id(full), _get_id(full.item)
    if (not cid or not seller or not bid or bid == seller or owner != seller
            or _get_id(short) != did or _get_id(getattr(short, 'item', None)) != lid
            or getattr(short, 'direction', None) != ItemDealDirections.OUT
            or getattr(short, 'status', None) not in (ItemDealStatuses.PAID, ItemDealStatuses.PENDING)
            or getattr(short, 'has_problem', False) or getattr(short, 'is_automated', False)
            or _get_id(getattr(short, 'user', None)) != bid
            or getattr(full, 'has_problem', None) is not False):
        return ''
    flags = (getattr(full, 'is_automated', None), getattr(full.item, 'is_automated', None))
    if (all(x is not False for x in flags) or any(x is True for x in flags)
            or getattr(short.item, 'is_automated', False)):
        return ''
    async with ctx.db() as session:
        epoch = await session.get(PaindRecoveryEpoch, _CHAT_RECOVERY)
    if not epoch or not _fresh(getattr(full, 'created_at', None), epoch.started_at):
        return ''
    private = await ctx.client.call('get_chat', chat_id=cid)
    members = [_get_id(u) for u in getattr(private, 'users', []) or []]
    if (_get_id(private) != cid or getattr(private, 'type', None) != ChatTypes.PM
            or len(members) != 2 or set(members) != {seller, bid}):
        return ''
    # Tie recipient to the specific order using API metadata, never chat text.
    if not any(_get_id(d) == did for d in getattr(private, 'deals', []) or []):
        message = getattr(private, 'last_message', None)
        if (getattr(message, 'event', None) not in (ChatMessageEvents.ITEM_PAID, ChatMessageEvents.OFFICIAL_ITEM_PAID)
                or _get_id(getattr(message, 'deal', None)) != did):
            return ''
    return cid


async def on_deal(ctx, short):
    a, did = ctx.account.id, _get_id(short)
    if not did:
        return False
    hint_item = _get_id(getattr(short, 'item', None))
    owned = False
    try:
        async with ctx.db() as session:
            rec = await session.get(PaindReceipt, (a, did))
            if rec is not None:
                owned = True
                if rec.state != 'ready':
                    return True
            elif hint_item:
                rule = await session.get(PaindRule, (a, hint_item))
                if rule is None or not rule.enabled:
                    return False
                owned = True
            elif not await session.scalar(select(PaindRule.lot_id).where(
                PaindRule.account_id == a, PaindRule.enabled.is_(True)
            ).limit(1)):
                return False
        full = await ctx.get_deal(did)
        if _get_id(full) != did:
            return owned
        lid = _get_id(getattr(full, 'item', None))
        bid = _get_id(getattr(full, 'user', None))
        cid = _get_id(getattr(full, 'chat', None))
        if not lid or hint_item and lid != hint_item:
            return owned
        if rec is None:
            async with ctx.db() as session:
                rule = await session.get(PaindRule, (a, lid))
                if rule is None or not rule.enabled:
                    return owned
                owned = True
                amount, bound = number(rule.tokens, 1), rule.bound_at
                if amount > PACK_LIMIT:
                    raise PaindError('Invalid pack size')
        owned = True
        if (getattr(full, 'direction', None) != ItemDealDirections.OUT
                or getattr(full, 'status', None) not in (ItemDealStatuses.PAID, ItemDealStatuses.PENDING)
                or getattr(full, 'has_problem', False) or getattr(full, 'is_automated', False)):
            return True
        owner = getattr(getattr(full.item, 'user', None), 'id', None)
        seller = ident(ctx.account.playerok_user_id)
        if not cid and getattr(full, 'chat', None) is None:
            cid = await _verified_missing_chat(ctx, short, full, seller, bid, owner)
        if not seller or not bid or bid == seller or not cid or (owner is not None and owner != seller):
            return True
        for obj, target in [('user', bid), ('chat', cid)]:
            hinted = _get_id(getattr(short, obj, None))
            if hinted and hinted != target:
                return True
        if rec is not None:
            if (rec.buyer_id, rec.chat_id, rec.lot_id) == (bid, cid, lid):
                await _notice(ctx, did)
            return True
        created = getattr(full, 'created_at', None)
        if not _fresh(created, bound):
            return True
        # The authoritative native contract is one sold item per paid deal.
        # Never infer quantity from lot stock, price, name or buyer messages.
        api = await gateway(ctx)
        if not ctx.cipher:
            raise PaindError('No cipher')
        claim = await _reserve(ctx, did, bid, lid, cid, amount, created)
        if claim is None:
            return True
        topup, kid, ciphertext = claim
        try:
            if topup:
                bal = await api.topup(kid, ctx.cipher.decrypt(ciphertext), amount)
            else:
                kid, raw, bal = await api.create(seller, bid, did, amount)
                ciphertext = ctx.cipher.encrypt(raw)
                if not ciphertext or ciphertext == raw:
                    raise PaindError('Key encryption failed')
            async with ctx.db() as session:
                async with session.begin():
                    w = await session.get(PaindWallet, (a, bid))
                    r = await session.get(PaindReceipt, (a, did))
                    if w.busy != did or r.state != 'applying' or (topup and w.key_id != kid):
                        raise PaindError('Changed claim')
                    w.key_id, w.encrypted_key, r.balance, r.state = kid, ciphertext, bal, 'ready'
        except Exception:
            await _state(ctx, did, 'applying', 'check_credit')
            await _notify(ctx, did, 'Результат начисления не подтверждён. Сверьте операцию в Paind Tokens; автоповтора не будет.')
            return True
        await _notice(ctx, did)
        return True
    except Exception:
        log.warning('Paind delivery could not proceed; verify accounting and chat state')
        return owned or not hint_item
