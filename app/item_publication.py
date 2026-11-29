from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from playerokapi.enums import TransactionProviderDirections, TransactionProviderIds
from playerokapi.exceptions import RequestFailedError, RequestPlayerokError, RequestSendingError


@dataclass(frozen=True)
class PublicationTariff:
    id: str
    name: str
    fee: Decimal


class PublicationChanged(Exception):
    """Playerok changed the price, balance or available options."""


class PublicationUnconfirmed(Exception):
    def __init__(self, item: Any, failure: Exception | None = None):
        self.item = item
        self.failure = failure


def publication_confirmed(item: Any) -> bool:
    status = getattr(item, "status", None)
    return getattr(status, "name", status) in {"APPROVED", "PENDING_APPROVAL", "PENDING_MODERATION"}


def amount(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def rubles(value: Decimal | int) -> str:
    return format(Decimal(value).normalize(), "f").replace(".", ",") + " ₽"


def tariff_price(item: Any) -> int:
    raw_price = getattr(item, "raw_price", None)
    return int(raw_price if raw_price is not None else item.price)


def parse_discount_price(text: str, base_price: int) -> int:
    if text in {"-", "—"}:
        return base_price
    price = int("".join(text.split()).removesuffix("₽"))
    if not 0 < price <= base_price * 95 // 100:
        raise ValueError("Скидка должна составлять минимум 5%")
    return price


def can_publish(item: Any) -> bool:
    status = getattr(item, "status", None)
    return getattr(item, "may_be_published", None) is not False and getattr(
        status, "name", status
    ) in {"DRAFT", "SOLD", "EXPIRED", "DECLINED"}


async def publication_tariffs(client: Any, item_id: str, price: int) -> list[PublicationTariff]:
    tariffs = []
    for status in await client.get_item_priority_statuses(item_id, price):
        if status is None or not status.id:
            continue
        fee = amount(status.price)
        if fee is not None and fee >= 0:
            tariffs.append(PublicationTariff(str(status.id), str(status.name or "Премиум"), fee))
    return sorted(tariffs, key=lambda tariff: tariff.fee)


async def publication_balance(client: Any) -> Decimal | None:
    try:
        balance = await client.balance()
        available = amount(balance.get("available")) if isinstance(balance, dict) else None
        if available is not None:
            return available
    except Exception:
        pass
    try:
        return amount((await client.viewer()).available_balance)
    except Exception:
        return None


@dataclass(frozen=True)
class PublicationFunds:
    available: Decimal | None
    pending: Decimal | None
    frozen: Decimal | None
    pending_eligible: bool = False

    def sources(self, fee: Decimal) -> list[dict[str, Any]]:
        if fee == 0:
            return [{"id": "LOCAL", "label": "Бесплатно", "balance": self.available, "remaining": self.available}]
        result = []
        if self.available is not None and self.available >= fee:
            result.append({"id": "LOCAL", "label": "Доступный баланс", "balance": self.available, "remaining": self.available - fee})
        if self.pending_eligible and self.pending is not None and self.pending >= fee:
            result.append({"id": "PENDING_INCOME", "label": "Ожидаемый доход", "balance": self.pending, "remaining": self.pending - fee})
        return result


async def publication_funds(client: Any) -> PublicationFunds:
    # Pending income and an administrative freeze are different fields.
    # Only accept the specific payment provider advertised by Playerok, never
    # substitute frozen funds or combine balances on our own.
    try:
        balance = await client.balance()
    except Exception:
        balance = None
    if not isinstance(balance, dict):
        return PublicationFunds(await publication_balance(client), None, None)
    available = amount(balance.get("available"))
    pending, frozen = amount(balance.get("pendingIncome")), amount(balance.get("frozen"))
    if available is None:
        available = await publication_balance(client)
    eligible = False
    if pending is not None and pending > 0:
        try:
            providers = await client.call("get_transaction_providers", TransactionProviderDirections.IN)
            eligible = any(
                getattr(getattr(row, "id", None), "name", getattr(row, "id", None)) == "PENDING_INCOME"
                and amount(getattr(row, "fee", None)) == 0
                and (getattr(row, "min_fee_amount", None) is None or amount(row.min_fee_amount) == 0)
                for row in providers or []
            )
        except Exception:
            pass
    return PublicationFunds(available, pending, frozen, eligible)


async def confirm_publication(
    client: Any, item_id: str, prices: tuple[int, int], tariff: PublicationTariff, balance: Decimal | None,
    *, provider: str = "LOCAL",
) -> Any:
    item = await client.get_item(item_id)
    if not can_publish(item) or (int(item.price), tariff_price(item)) != prices:
        raise PublicationChanged()
    tariffs = await publication_tariffs(client, item_id, prices[1])
    if not any(option.id == tariff.id and option.fee == tariff.fee for option in tariffs):
        raise PublicationChanged()
    if provider not in {"LOCAL", "PENDING_INCOME"} or (tariff.fee == 0 and provider != "LOCAL"):
        raise PublicationChanged()
    if tariff.fee > 0:
        if provider == "PENDING_INCOME":
            funds = await publication_funds(client)
            current_balance = funds.pending if funds.pending_eligible else None
        else:
            current_balance = await publication_balance(client)
        if current_balance is None or current_balance < tariff.fee or current_balance != balance:
            raise PublicationChanged()
    result = None
    failure = None
    try:
        if provider == "PENDING_INCOME":
            result = await client.publish_item(item_id, tariff.id, transaction_provider_id=TransactionProviderIds.PENDING_INCOME)
        else:
            result = await client.publish_item(item_id, tariff.id)
    except RequestPlayerokError as exc:
        if not exc.json.get("data"):
            raise
        failure = exc
    except (RequestFailedError, RequestSendingError, KeyError, TypeError, ValueError) as exc:
        # A response error can arrive after the marketplace has accepted the listing.
        failure = exc

    if publication_confirmed(result):
        return result
    try:
        current = await client.get_item(item_id)
    except Exception:
        current = result
    if publication_confirmed(current):
        return current
    raise PublicationUnconfirmed(current or result, failure)
