"""Account-scoped sales analytics and exact (integer kopeck) profit estimates."""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import ForeignKey, Integer, String, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column

from playerokapi.enums import ItemDealDirections

from .models import Base, PlayerokAccount

MAX_MONEY = 1_000_000_000  # kopecks, 10 million rubles
MAX_RATE = 10_000  # basis points, 100%
PREMIUM_STEP = 50_000
PREMIUM_FEE = 2_500
DEFAULT_WITHDRAWAL = 600
MAX_PAGES = 10
PAGE_SIZE = 24
CACHE_TTL = 45
COMPLETED = {"CONFIRMED", "CONFIRMED_AUTOMATICALLY"}
OPEN = {"PAID", "PENDING", "SENT"}


class ProfitError(ValueError):
    pass


class ProfitCost(Base):
    __tablename__ = "profit_costs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[Any] = mapped_column(ForeignKey("playerok_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    scope: Mapped[str] = mapped_column(String(8), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False)
    purchase_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    category_bp: Mapped[int] = mapped_column(Integer, nullable=False)
    withdrawal_bp: Mapped[int] = mapped_column(Integer, nullable=False)
    premium_mode: Mapped[str] = mapped_column(String(8), nullable=False)
    premium_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    sale_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    __table_args__ = (UniqueConstraint("account_id", "scope", "resource_id", name="uq_profit_cost_resource"),)


def enum_name(value: Any) -> str:
    return str(getattr(value, "name", value) or "")


def units(value: Any, maximum: int, label: str) -> int:
    """Convert rubles/percent to hundredths, rejecting invalid precision."""
    if type(value) not in (str, int, float, Decimal):
        raise ProfitError(f"Введите {label}.")
    text = str(value).strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", text):
        raise ProfitError(f"Некорректное значение: {label}.")
    try:
        number = Decimal(text) * 100
    except (InvalidOperation, ValueError):
        raise ProfitError(f"Некорректное значение: {label}.") from None
    if not number.is_finite() or number < 0 or number > maximum or number != number.to_integral_value():
        raise ProfitError(f"Некорректное значение: {label}. Допустимо до двух знаков после запятой.")
    return int(number)


def money_from_api(value: Any) -> int | None:
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result > Decimal(MAX_MONEY) / 100:
            return None
        return int((result * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        return None


def format_units(cents: int | None) -> str | None:
    if cents is None:
        return None
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def fee(value: int, rate: int) -> int:
    return (value * rate + 5000) // 10000


@dataclass(frozen=True)
class Costs:
    purchase: int
    category: int
    withdrawal: int
    premium_mode: str
    premium: int = 0
    sale: int | None = None

    @classmethod
    def from_row(cls, row: ProfitCost) -> "Costs":
        return cls(row.purchase_cents, row.category_bp, row.withdrawal_bp,
                   row.premium_mode, row.premium_cents, row.sale_cents)

    def json(self) -> dict[str, Any]:
        return {
            "purchasePrice": format_units(self.purchase), "categoryCommission": format_units(self.category),
            "withdrawalCommission": format_units(self.withdrawal), "premiumMode": self.premium_mode,
            "premiumPrice": format_units(self.premium), "salePrice": format_units(self.sale),
        }


def read_costs(body: dict[str, Any], *, scope: str) -> Costs:
    if set(body) - {"purchasePrice", "categoryCommission", "withdrawalCommission", "premiumMode", "premiumPrice", "salePrice"}:
        raise ProfitError("Неизвестные поля расчёта.")
    mode = body.get("premiumMode")
    if mode not in ("none", "auto", "manual"):
        raise ProfitError("Выберите способ расчёта премиума.")
    sale = units(body.get("salePrice"), MAX_MONEY, "цену продажи") if scope == "deal" else None
    if scope == "deal" and not sale:
        raise ProfitError("Цена продажи должна быть больше нуля.")
    return Costs(
        units(body.get("purchasePrice"), MAX_MONEY, "закупочную цену"),
        units(body.get("categoryCommission"), MAX_RATE, "комиссию категории (0–100%)"),
        units(body.get("withdrawalCommission", "6"), MAX_RATE, "комиссию вывода (0–100%)"),
        mode, units(body.get("premiumPrice"), MAX_MONEY, "стоимость премиума") if mode == "manual" else 0,
        sale,
    )


def estimate(price: int, costs: Costs) -> dict[str, int]:
    category_fee = fee(price, costs.category)
    proceeds = price - category_fee
    premium = ((price + PREMIUM_STEP - 1) // PREMIUM_STEP * PREMIUM_FEE
               if costs.premium_mode == "auto" else costs.premium if costs.premium_mode == "manual" else 0)
    balance = proceeds - premium
    withdrawal_fee = fee(max(0, balance), costs.withdrawal)
    net = balance - withdrawal_fee
    return {
        "sale": price, "categoryFee": category_fee, "afterCategory": proceeds,
        "premiumFee": premium, "balanceAfterPremium": balance, "withdrawalFee": withdrawal_fee,
        "withdrawalAmount": max(0, net), "net": net, "purchase": costs.purchase, "profit": net - costs.purchase,
    }


@dataclass(frozen=True)
class Sale:
    id: str
    lot_id: str | None
    name: str
    status: str
    price: int | None
    created: datetime | None


def parse_date(value: Any) -> datetime | None:
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def sale_record(deal: Any, own_id: str | None = None) -> Sale | None:
    if not getattr(deal, "id", None):
        return None
    direction = enum_name(getattr(deal, "direction", None))
    if direction and direction != "OUT":
        return None
    item = getattr(deal, "item", None)
    item_owner = getattr(getattr(item, "user", None), "id", None)
    if own_id and item_owner and str(item_owner) != own_id:
        return None
    lot_id = getattr(item, "id", None)
    return Sale(
        str(deal.id), str(lot_id) if lot_id else None,
        str(getattr(item, "name", None) or "Лот")[:256], enum_name(getattr(deal, "status", None)),
        money_from_api(getattr(item, "price", None)), parse_date(getattr(deal, "created_at", None)),
    )


def period_dates(days: int, tz_name: str, now: datetime | None = None) -> tuple[date, date, Any]:
    if days not in (1, 7, 30):
        raise ProfitError("Выберите период: 1, 7 или 30 дней.")
    if not isinstance(tz_name, str) or len(tz_name) > 100:
        raise ProfitError("Некорректный часовой пояс.")
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ProfitError("Некорректный часовой пояс.") from None
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    return today - timedelta(days=days - 1), today, tz


@dataclass
class Snapshot:
    rows: list[Sale]
    partial: bool
    expires: float


class ProfitAnalytics:
    def __init__(self, db: Any):
        self.db = db
        self.cache: dict[Any, Snapshot] = {}
        self.locks: dict[Any, asyncio.Lock] = {}

    async def sales(self, account_id: Any, client: Any, own_id: str | None = None) -> Snapshot:
        lock = self.locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            cached = self.cache.get(account_id)
            if cached and cached.expires > time.monotonic():
                return cached
            rows: dict[str, Sale] = {}
            cursors: set[str] = set()
            cursor, partial = None, False
            for i in range(MAX_PAGES):
                try:
                    page = await client.get_deals(direction=ItemDealDirections.OUT, count=PAGE_SIZE, after_cursor=cursor)
                    if page is None:
                        raise ProfitError("Playerok не вернул список продаж.")
                except Exception:
                    if i == 0:
                        raise
                    partial = True
                    break
                for deal in getattr(page, "deals", None) or []:
                    if (record := sale_record(deal, own_id)) is not None:
                        rows.setdefault(record.id, record)
                info = getattr(page, "page_info", None)
                if not getattr(info, "has_next_page", False):
                    break
                next_cursor = getattr(info, "end_cursor", None)
                if not next_cursor or next_cursor in cursors or i == MAX_PAGES - 1:
                    partial = True
                    break
                cursors.add(next_cursor)
                cursor = next_cursor
            snapshot = Snapshot(list(rows.values()), partial, time.monotonic() + CACHE_TTL)
            self.cache = {key: value for key, value in self.cache.items() if value.expires > time.monotonic()}
            if len(self.cache) >= 100:
                self.cache.pop(next(iter(self.cache)))
            self.cache[account_id] = snapshot
            return snapshot

    async def profiles(self, account_id: Any) -> dict[tuple[str, str], Costs]:
        async with self.db() as session:
            rows = await session.scalars(select(ProfitCost).where(ProfitCost.account_id == account_id))
            return {(row.scope, row.resource_id): Costs.from_row(row) for row in rows}

    async def summary(self, account_id: Any, client: Any, days: int, tz_name: str, own_id: str | None = None) -> dict[str, Any]:
        start, end, tz = period_dates(days, tz_name)
        snapshot = await self.sales(account_id, client, own_id)
        profiles = await self.profiles(account_id)
        return aggregate(snapshot, profiles, start, end, tz)

    async def profile(self, account_id: Any, scope: str, identifier: str, lot_id: str | None = None) -> tuple[Costs | None, str | None]:
        async with self.db() as session:
            row = await session.scalar(select(ProfitCost).where(
                ProfitCost.account_id == account_id, ProfitCost.scope == scope, ProfitCost.resource_id == identifier,
            ))
            if row:
                return Costs.from_row(row), scope
            if scope == "deal" and lot_id:
                row = await session.scalar(select(ProfitCost).where(
                    ProfitCost.account_id == account_id, ProfitCost.scope == "lot", ProfitCost.resource_id == lot_id,
                ))
                if row:
                    return Costs.from_row(row), "lot"
        return None, None

    async def store(self, account_id: Any, scope: str, identifier: str, costs: Costs) -> None:
        async with self.db() as session:
            await session.get(PlayerokAccount, account_id, with_for_update=True)
            row = await session.scalar(select(ProfitCost).where(
                ProfitCost.account_id == account_id, ProfitCost.scope == scope, ProfitCost.resource_id == identifier,
            ))
            if row is None:
                row = ProfitCost(account_id=account_id, scope=scope, resource_id=identifier)
                session.add(row)
            row.purchase_cents, row.category_bp, row.withdrawal_bp = costs.purchase, costs.category, costs.withdrawal
            row.premium_mode, row.premium_cents, row.sale_cents = costs.premium_mode, costs.premium, costs.sale
            await session.commit()


def aggregate(snapshot: Snapshot, profiles: dict[tuple[str, str], Costs], start: date, end: date, tz: Any) -> dict[str, Any]:
    daily = {(start + timedelta(days=i)).isoformat(): {"turnover": 0, "count": 0}
             for i in range((end - start).days + 1)}
    rows = []
    completed, open_count, returned, unknown, missing_price, covered, unknown_date = 0, 0, 0, 0, 0, 0, 0
    turnover = 0
    totals = {key: 0 for key in ("categoryFee", "premiumFee", "withdrawalFee", "purchase", "profit", "net")}
    popular: dict[str, dict[str, Any]] = {}
    for sale in sorted(snapshot.rows, key=lambda s: s.created or datetime.min.replace(tzinfo=timezone.utc), reverse=True):
        if sale.created is None:
            unknown_date += 1
            continue
        day = sale.created.astimezone(tz).date().isoformat()
        if day not in daily:
            continue
        specific = profiles.get(("deal", sale.id))
        default = profiles.get(("lot", sale.lot_id)) if sale.lot_id else None
        costs = specific or default
        price = specific.sale if specific and specific.sale is not None else sale.price
        profit = None
        if sale.status in COMPLETED:
            completed += 1
            daily[day]["count"] += 1
            if price is None:
                missing_price += 1
            else:
                turnover += price
                daily[day]["turnover"] += price
            key = sale.lot_id or sale.id
            product = popular.setdefault(key, {"name": sale.name, "count": 0, "turnover": 0})
            product["count"] += 1
            product["turnover"] += price or 0
            if price is not None and costs is not None:
                calculation = estimate(price, costs)
                covered += 1
                profit = calculation["profit"]
                for key in totals:
                    totals[key] += calculation[key]
        elif sale.status in OPEN:
            open_count += 1
        elif sale.status == "ROLLED_BACK":
            returned += 1
        else:
            unknown += 1
        rows.append({
            "id": sale.id, "lotId": sale.lot_id, "name": sale.name, "status": sale.status,
            "time": sale.created.isoformat(), "price": format_units(price), "profit": format_units(profit),
            "costSource": "deal" if specific else "lot" if default else None,
        })
    top = sorted(popular.values(), key=lambda p: (-p["turnover"], -p["count"], p["name"]))[:5]
    return {
        "start": start.isoformat(), "end": end.isoformat(), "completed": completed, "open": open_count,
        "returned": returned, "unknown": unknown, "turnover": format_units(turnover),
        "missingPrice": missing_price, "unknownDate": unknown_date, "covered": covered,
        "partial": snapshot.partial, "sampleLimit": MAX_PAGES * PAGE_SIZE,
        **{key: format_units(value) if covered else None for key, value in totals.items()},
        "daily": [{"date": day, "count": row["count"], "turnover": format_units(row["turnover"])}
                  for day, row in daily.items()],
        "top": [{**row, "turnover": format_units(row["turnover"])} for row in top],
        "rows": rows,
    }
