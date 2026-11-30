"""Seller-owned CRM populated only from the marketplace's outgoing deals.

No buyer secrets, message contents, obtaining fields or external lookups are
stored. Data and every query are scoped to the connected seller account.
"""
from __future__ import annotations

import asyncio
import time
import weakref
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, case, func, select
from sqlalchemy.orm import Mapped, mapped_column

from playerokapi.enums import ItemDealDirections
from .models import Base, PlayerokAccount
from .profit_analytics import COMPLETED, OPEN, enum_name, format_units, money_from_api, parse_date

MAX_PAGES = 10
SOURCE_PAGE_SIZE = 24
SYNC_COOLDOWN = 30
LIST_SIZE = 12
HISTORY_SIZE = 10
NOTE_MAX = 1000
SORTS = {"recent", "turnover", "orders"}
FILTERS = {"all", "repeat", "active", "vip"}
CDN = "c4ff76d3-4b2c-44ab-8aa4-50f756d57464.selcdn.net"
_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_attempts: dict[str, tuple[float, str | None]] = {}


class CrmError(ValueError):
    pass


class Customer(Base):
    __tablename__ = "crm_customers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[Any] = mapped_column(ForeignKey("playerok_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    username_key: Mapped[str] = mapped_column(String(256), nullable=False)
    avatar: Mapped[str | None] = mapped_column(String(2048))
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    vip: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    __table_args__ = (UniqueConstraint("account_id", "external_id", name="uq_crm_customer"),)


class CustomerDeal(Base):
    __tablename__ = "crm_customer_deals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[Any] = mapped_column(ForeignKey("playerok_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("crm_customers.id", ondelete="CASCADE"), nullable=False, index=True)
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    amount_cents: Mapped[int | None] = mapped_column(Integer)
    created: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    chat_id: Mapped[str | None] = mapped_column(String(128))
    __table_args__ = (UniqueConstraint("account_id", "external_id", name="uq_crm_deal"),)


class CustomerSync(Base):
    __tablename__ = "crm_sync"
    account_id: Mapped[Any] = mapped_column(ForeignKey("playerok_accounts.id", ondelete="CASCADE"), primary_key=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    partial: Mapped[bool] = mapped_column(Boolean, nullable=False)
    imported: Mapped[int] = mapped_column(Integer, nullable=False)


def identifier(value: Any) -> str | None:
    if not isinstance(value, (int, str)):
        return None
    value = str(value)
    return value if 0 < len(value) <= 128 and all(ord(c) >= 32 for c in value) else None


def avatar_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 2048 or "\\" in value or any(ord(c)<32 for c in value):
        return None
    if value.startswith("//"):
        value = "https:" + value
    elif value.startswith("/"):
        value = "https://playerok.com" + value
    try:
        u = urlsplit(value)
        host = u.hostname or ""
        if u.scheme == "https" and u.username is None and u.password is None and u.port in (None, 443) and (
            host == "playerok.com" or host.endswith(".playerok.com") or host == CDN
        ):
            return value
    except ValueError:
        pass
    return None


@dataclass(frozen=True)
class Record:
    deal_id: str
    buyer_id: str
    username: str | None
    avatar: str | None
    title: str
    status: str
    price: int | None
    created: datetime | None
    chat_id: str | None


def outgoing_record(deal: Any, own_id: str) -> Record | None:
    direction = enum_name(getattr(deal, "direction", None))
    if direction and direction != "OUT":
        return None
    item = getattr(deal, "item", None)
    item_owner = identifier(getattr(getattr(item, "user", None), "id", None))
    if item_owner and item_owner != own_id:
        return None
    buyer = getattr(deal, "user", None)
    buyer_id = identifier(getattr(buyer, "id", None))
    deal_id = identifier(getattr(deal, "id", None))
    if not buyer_id or buyer_id == own_id or not deal_id:
        return None
    name = getattr(buyer, "username", None)
    return Record(
        deal_id, buyer_id, name[:128] if isinstance(name, str) and name.strip() else None,
        avatar_url(getattr(buyer, "avatar_url", None)),
        str(getattr(item, "name", None) or "Товар")[:256],
        enum_name(getattr(deal, "status", None))[:40] or "UNKNOWN",
        money_from_api(getattr(item, "price", None)),
        parse_date(getattr(deal, "created_at", None)),
        identifier(getattr(getattr(deal, "chat", None), "id", None)),
    )


def iso(value: Any) -> str | None:
    parsed = parse_date(value)
    return parsed.isoformat() if parsed else None


def validate_note(body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict) or not body or set(body) - {"note", "vip"}:
        raise CrmError("Некорректные параметры карточки.")
    if "note" in body:
        if not isinstance(body["note"], str) or len(body["note"]) > NOTE_MAX:
            raise CrmError(f"Заметка должна быть не длиннее {NOTE_MAX} символов.")
        body = {**body, "note": body["note"].strip()}
    if "vip" in body and type(body["vip"]) is not bool:
        raise CrmError("Некорректная отметка VIP.")
    return body


class CustomerCRM:
    def __init__(self, db: Any):
        self.db = db
        self._reads = asyncio.Semaphore(4)

    async def sync_info(self, account_id: Any) -> dict[str, Any]:
        async with self.db() as session:
            row = await session.get(CustomerSync, account_id)
        error = _attempts.get(str(account_id), (0, None))[1]
        return {"lastSync": iso(row.updated_at) if row else None, "partial": bool(row.partial) if row else False,
                "imported": row.imported if row else 0, "syncError": error}

    async def ensure_loaded(self, account: PlayerokAccount, gateway: Any) -> None:
        state = await self.sync_info(account.id)
        if state["lastSync"] is None:
            await self.sync(account, gateway)

    async def sync(self, account: PlayerokAccount, gateway: Any) -> dict[str, Any]:
        key = str(account.id)
        lock = _locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _locks[key] = lock
        async with lock:
            prior = _attempts.get(key)
            if prior and time.monotonic() - prior[0] < SYNC_COOLDOWN:
                return await self.sync_info(account.id)
            state = await self.sync_info(account.id)
            last = parse_date(state["lastSync"])
            if last and (datetime.now(timezone.utc) - last).total_seconds() < SYNC_COOLDOWN:
                return state
            rows: dict[str, Record] = {}
            partial = False
            successful = False
            error = None
            try:
                async with self._reads:
                    client = await gateway.get_client(account)
                    cursor = None
                    seen = set()
                    for _ in range(MAX_PAGES):
                        response = await client.get_deals(direction=ItemDealDirections.OUT, count=SOURCE_PAGE_SIZE, after_cursor=cursor)
                        if response is None or not isinstance(getattr(response, "deals", None), (list, tuple)):
                            raise CrmError("Playerok временно не вернул сделки.")
                        successful = True
                        for deal in response.deals:
                            record = outgoing_record(deal, str(account.playerok_user_id))
                            if record is not None:
                                rows.setdefault(record.deal_id, record)
                        info = getattr(response, "page_info", None)
                        if not getattr(info, "has_next_page", False):
                            partial = False
                            break
                        partial = True
                        next_cursor = getattr(info, "end_cursor", None)
                        if not next_cursor or next_cursor in seen:
                            break
                        seen.add(next_cursor)
                        cursor = next_cursor
            except Exception:
                partial = True
                error = "Не удалось полностью обновить сделки. Сохранённые данные доступны."
            if successful:
                await self._save(account.id, list(rows.values()), partial)
            if len(_attempts) >= 512 and key not in _attempts:
                _attempts.pop(next(iter(_attempts)))
            _attempts[key] = (time.monotonic(), error)
            return await self.sync_info(account.id)

    async def _save(self, account_id: Any, records: list[Record], partial: bool) -> None:
        async with self.db() as session:
            # Account-row lock serializes sync writes on PostgreSQL.
            if await session.get(PlayerokAccount, account_id, with_for_update=True) is None:
                raise CrmError("Аккаунт не найден.")
            first: dict[str, Record] = {}
            for row in records:
                first.setdefault(row.buyer_id, row)
            existing = {}
            if first:
                existing = {row.external_id: row for row in (await session.scalars(select(Customer).where(
                    Customer.account_id == account_id, Customer.external_id.in_(list(first))
                ))).all()}
            for ext, record in first.items():
                customer = existing.get(ext)
                if customer is None:
                    customer = Customer(account_id=account_id, external_id=ext, username=record.username or "Покупатель",
                                        username_key=(record.username or "Покупатель").casefold()[:256], avatar=record.avatar)
                    session.add(customer)
                    existing[ext] = customer
                else:
                    if record.username:
                        customer.username = record.username
                        customer.username_key = record.username.casefold()[:256]
                    if record.avatar:
                        customer.avatar = record.avatar
            await session.flush()
            deals = {}
            if records:
                deals = {row.external_id: row for row in (await session.scalars(select(CustomerDeal).where(
                    CustomerDeal.account_id == account_id, CustomerDeal.external_id.in_([r.deal_id for r in records])
                ))).all()}
            for record in records:
                customer = existing[record.buyer_id]
                row = deals.get(record.deal_id)
                if row is None:
                    row = CustomerDeal(account_id=account_id, customer_id=customer.id, external_id=record.deal_id,
                                       title=record.title, status=record.status, amount_cents=record.price,
                                       created=record.created, chat_id=record.chat_id)
                    session.add(row)
                else:
                    # Do not transfer a previously observed deal to a different customer.
                    if row.customer_id != customer.id:
                        continue
                    row.status = record.status
                    if record.price is not None:
                        row.amount_cents = record.price
                    if record.created:
                        row.created = record.created
                    if record.chat_id:
                        row.chat_id = record.chat_id
                    if record.title != "Товар":
                        row.title = record.title
            stamp = await session.get(CustomerSync, account_id)
            if stamp is None:
                stamp = CustomerSync(account_id=account_id)
                session.add(stamp)
            stamp.updated_at = datetime.now(timezone.utc)
            stamp.partial = partial
            stamp.imported = len(records)
            await session.commit()

    @staticmethod
    def _stats(account_id: Any):
        done = CustomerDeal.status.in_(COMPLETED)
        return select(
            CustomerDeal.customer_id.label("cid"), func.count().label("orders"),
            func.sum(case((done, 1), else_=0)).label("completed"),
            func.sum(case((CustomerDeal.status.in_(OPEN), 1), else_=0)).label("active"),
            func.sum(case((CustomerDeal.status == "ROLLED_BACK", 1), else_=0)).label("refunded"),
            func.sum(case((done & CustomerDeal.amount_cents.is_not(None), CustomerDeal.amount_cents), else_=0)).label("turnover"),
            func.sum(case((done & CustomerDeal.amount_cents.is_(None), 1), else_=0)).label("unpriced"),
            func.max(CustomerDeal.created).label("latest"),
        ).where(CustomerDeal.account_id == account_id).group_by(CustomerDeal.customer_id).subquery()

    @staticmethod
    def _buyer(row: Any) -> dict[str, Any]:
        buyer, orders, completed, active, refunded, turnover, unpriced, latest = row
        return {"id": buyer.id, "username": buyer.username, "avatar": buyer.avatar, "vip": bool(buyer.vip),
                "orders": orders or 0, "completed": completed or 0, "active": active or 0, "refunded": refunded or 0,
                "turnover": format_units(int(turnover or 0)), "unpriced": unpriced or 0, "lastDeal": iso(latest)}

    @classmethod
    def _query(cls, account_id: Any):
        stats = cls._stats(account_id)
        query = select(Customer, stats.c.orders, stats.c.completed, stats.c.active, stats.c.refunded,
                       stats.c.turnover, stats.c.unpriced, stats.c.latest).outerjoin(
            stats, Customer.id == stats.c.cid).where(Customer.account_id == account_id)
        return query, stats

    async def list(self, account_id: Any, *, q: str = "", sort: str = "recent", filter_: str = "all", page: int = 0) -> dict[str, Any]:
        if not isinstance(q, str) or len(q) > 120 or sort not in SORTS or filter_ not in FILTERS or type(page) is not int or not 0 <= page <= 100000:
            raise CrmError("Некорректные параметры поиска.")
        query, stats = self._query(account_id)
        if q.strip():
            query = query.where(Customer.username_key.contains(q.strip().casefold(), autoescape=True))
        if filter_ == "repeat":
            query = query.where(stats.c.completed >= 2)
        elif filter_ == "active":
            query = query.where(stats.c.active > 0)
        elif filter_ == "vip":
            query = query.where(Customer.vip.is_(True))
        async with self.db() as session:
            total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
            summary = (await session.execute(select(
                func.count(Customer.id), func.coalesce(func.sum(case((stats.c.completed>=2, 1), else_=0)),0),
                func.coalesce(func.sum(stats.c.turnover),0),
            ).outerjoin(stats, Customer.id == stats.c.cid).where(Customer.account_id == account_id))).one()
            pages = max(1, (total + LIST_SIZE - 1) // LIST_SIZE)
            page = min(page, pages - 1)
            ordering = {"recent": stats.c.latest, "turnover": stats.c.turnover, "orders": stats.c.orders}[sort]
            rows = (await session.execute(query.order_by(ordering.desc().nulls_last(), Customer.id.desc()).offset(page*LIST_SIZE).limit(LIST_SIZE))).all()
        return {"items": [self._buyer(row) for row in rows], "total": total, "page": page, "pages": pages,
                "summary": {"buyers": summary[0], "repeat": summary[1], "turnover": format_units(int(summary[2]))},
                **await self.sync_info(account_id)}

    async def detail(self, account_id: Any, buyer_id: int, page: int = 0) -> dict[str, Any]:
        if type(buyer_id) is not int or not 1<=buyer_id<=2147483647:
            raise LookupError("Покупатель не найден.")
        if type(page) is not int or not 0 <= page <= 100000:
            raise CrmError("Некорректная страница.")
        query, _ = self._query(account_id)
        async with self.db() as session:
            row = (await session.execute(query.where(Customer.id == buyer_id))).one_or_none()
            if row is None:
                raise LookupError("Покупатель не найден.")
            buyer = row[0]
            history = select(CustomerDeal).where(CustomerDeal.account_id == account_id, CustomerDeal.customer_id == buyer.id)
            total = await session.scalar(select(func.count()).select_from(history.subquery())) or 0
            pages = max(1, (total + HISTORY_SIZE - 1) // HISTORY_SIZE)
            page = min(page, pages - 1)
            deals = (await session.scalars(history.order_by(CustomerDeal.created.desc().nulls_last(), CustomerDeal.id.desc()).offset(page*HISTORY_SIZE).limit(HISTORY_SIZE))).all()
            recent_chat = await session.scalar(history.where(CustomerDeal.chat_id.is_not(None)).order_by(
                CustomerDeal.created.desc().nulls_last(), CustomerDeal.id.desc()).limit(1))
        return {**self._buyer(row), "note": buyer.note, "chatId": recent_chat.chat_id if recent_chat else None,
                "page": page, "pages": pages,
                "history": [{"id": d.external_id, "title": d.title, "status": d.status, "amount": format_units(d.amount_cents),
                             "time": iso(d.created)} for d in deals]}

    async def update(self, account_id: Any, buyer_id: int, data: dict[str, Any]) -> dict[str, Any]:
        if type(buyer_id) is not int or not 1<=buyer_id<=2147483647:
            raise LookupError("Покупатель не найден.")
        patch = validate_note(data)
        async with self.db() as session:
            buyer = await session.scalar(select(Customer).where(Customer.account_id == account_id, Customer.id == buyer_id).with_for_update())
            if buyer is None:
                raise LookupError("Покупатель не найден.")
            for key, value in patch.items():
                setattr(buyer, key, value)
            await session.commit()
        return await self.detail(account_id, buyer_id)
