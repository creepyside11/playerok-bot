from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from aiohttp.test_utils import TestClient, TestServer
from app.db import init_db, make_engine, make_session_factory
from app.miniapp import MiniApp
from app.models import TelegramUser, PlayerokAccount
from app.plugin_system import PluginManager
from app.profit_analytics import (
    Costs, ProfitError, Sale, Snapshot, aggregate, estimate, format_units, period_dates, read_costs,
)
from tests.test_miniapp import TOKEN, authorize


@pytest.mark.parametrize(("price", "premium"), [(1, 2500), (50000, 2500), (50001, 5000), (100000, 5000), (100001, 7500)])
def test_premium_steps(price, premium):
    result = estimate(price, Costs(0, 0, 600, "auto"))
    assert result["premiumFee"] == premium


def test_complete_profit_and_negative_balance():
    result = estimate(100000, Costs(25000, 2000, 600, "auto"))
    assert result == {
        "sale": 100000, "categoryFee": 20000, "afterCategory": 80000,
        "premiumFee": 5000, "balanceAfterPremium": 75000, "withdrawalFee": 4500,
        "withdrawalAmount": 70500, "net": 70500, "purchase": 25000, "profit": 45500,
    }
    result = estimate(100, Costs(0, 2000, 600, "auto"))
    assert result["withdrawalAmount"] == 0 and result["withdrawalFee"] == 0 and result["profit"] == -2420


def values(**patch):
    return {"salePrice": "1000", "purchasePrice": "250", "categoryCommission": "20",
            "withdrawalCommission": "6", "premiumMode": "auto", "premiumPrice": "0"} | patch


@pytest.mark.parametrize("patch", [
    {"purchasePrice": "-1"}, {"categoryCommission": "101"}, {"withdrawalCommission": "100.01"},
    {"premiumMode": "bad"}, {"salePrice": "0"}, {"premiumMode": "manual", "premiumPrice": "1.234"},
    {"purchasePrice": True}, {"purchasePrice": "1e99999999999"}, {"purchasePrice": "NaN"},
])
def test_costs_validation(patch):
    with pytest.raises(ProfitError):
        read_costs(values(**patch), scope="deal")


def test_manual_and_free_premium_and_rounding():
    costs = read_costs(values(premiumMode="manual", premiumPrice="12,34"), scope="deal")
    assert estimate(costs.sale, costs)["premiumFee"] == 1234
    assert estimate(100, Costs(0, 125, 600, "none"))["categoryFee"] == 1
    assert estimate(100, Costs(0, 125, 600, "none"))["withdrawalFee"] == 6
    assert read_costs(values(), scope="lot").sale is None


def test_analytics_does_not_fake_missing_costs_or_count_returns():
    records = [
        Sale("1", "lot", "Товар", "CONFIRMED", 100000, datetime(2026, 11, 29, 12, tzinfo=timezone.utc)),
        Sale("2", "lot", "Товар", "CONFIRMED_AUTOMATICALLY", 50000, datetime(2026, 11, 29, 15, tzinfo=timezone.utc)),
        Sale("3", "other", "Другой", "CONFIRMED", 20000, datetime(2026, 11, 29, 14, tzinfo=timezone.utc)),
        Sale("4", "lot", "Товар", "ROLLED_BACK", 100000, datetime(2026, 11, 29, 16, tzinfo=timezone.utc)),
        Sale("5", "lot", "Товар", "SENT", 100000, datetime(2026, 11, 29, 16, tzinfo=timezone.utc)),
        Sale("6", "lot", "Товар", "CONFIRMED", None, datetime(2026, 11, 29, 16, tzinfo=timezone.utc)),
        Sale("7", "lot", "Товар", "CONFIRMED", 1000, None),
    ]
    costs = Costs(25000, 2000, 600, "auto")
    override = Costs(10000, 1000, 600, "none", sale=50000)
    start, end, tz = period_dates(1, "Europe/Istanbul", datetime(2026, 11, 29, 12, tzinfo=timezone.utc))
    result = aggregate(Snapshot(records, True, 0), {("lot", "lot"): costs, ("deal", "2"): override}, start, end, tz)
    assert result["completed"] == 4 and result["open"] == 1 and result["returned"] == 1
    assert result["covered"] == 2 and result["missingPrice"] == 1 and result["unknownDate"] == 1
    assert result["turnover"] == "1700.00"
    assert result["profit"] == format_units(45500 + 32300)
    assert result["partial"]
    assert next(r for r in result["rows"] if r["id"] == "3")["profit"] is None


def test_local_day_boundary():
    start, end, tz = period_dates(1, "Europe/Istanbul", datetime(2026, 11, 28, 22, 0, tzinfo=timezone.utc))
    assert start == end == date(2026, 11, 29)
    sale = Sale("1", "lot", "Товар", "CONFIRMED", 1000, datetime(2026, 11, 28, 22, tzinfo=timezone.utc))
    data = aggregate(Snapshot([sale], False, 0), {}, start, end, tz)
    assert data["completed"] == 1 and data["profit"] is None


@pytest.mark.asyncio
async def test_analytics_routes_cost_profiles_and_account_scope(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/profit.db")
    await init_db(engine)
    db = make_session_factory(engine)
    try:
        async with db() as session:
            session.add_all([TelegramUser(id=101), TelegramUser(id=102)])
            await session.flush()
            own = PlayerokAccount(tg_user_id=101, playerok_user_id="own", username="own", cookies_encrypted="hidden", user_agent="test")
            other = PlayerokAccount(tg_user_id=102, playerok_user_id="other", username="other", cookies_encrypted="hidden", user_agent="test")
            session.add_all([own, other])
            await session.commit()
        now = datetime.now(timezone.utc).isoformat()
        lot = NS(id="lot", name="Товар", price=1000, user=NS(id="own"))
        own_deal = NS(id="deal", direction="OUT", status="CONFIRMED", item=lot, created_at=now)
        other_deal = NS(id="foreign", direction="OUT", status="CONFIRMED", item=NS(id="foreign-lot", user=NS(id="other")), created_at=now)
        incoming = NS(id="in", direction="IN", status="CONFIRMED", item=lot, created_at=now)
        pok = NS(get_deals=AsyncMock(side_effect=[
            NS(deals=[own_deal], page_info=NS(has_next_page=True, end_cursor="page2")),
            NS(deals=[own_deal, incoming, other_deal], page_info=NS(has_next_page=False, end_cursor=None)),
        ]), get_deal=AsyncMock(side_effect=lambda id: {"deal": own_deal, "foreign": other_deal, "in": incoming}.get(id)),
            get_item=AsyncMock(return_value=lot))
        gateway = NS(get_client=AsyncMock(return_value=pok))
        async with TestClient(TestServer(MiniApp(db, gateway, PluginManager(db), TOKEN).create_app())) as client:
            base = f"/api/accounts/{own.id}/analytics"
            headers = authorize()
            assert (await client.get(f"/api/accounts/{other.id}/analytics", headers=headers)).status == 404
            assert (await client.get(base + "?days=100", headers=headers)).status == 400
            result = await (await client.get(base + "?days=7", headers=headers)).json()
            assert result["completed"] == 1 and result["turnover"] == "1000.00" and result["profit"] is None
            assert pok.get_deals.await_count == 2
            response = await client.patch(base + "/costs/lot/lot", headers=headers, json=values())
            assert response.status == 200, await response.text()
            profile = await (await client.get(base + "/costs/deal/deal", headers=headers)).json()
            assert profile["source"] == "lot"
            result = await (await client.get(base, headers=headers)).json()
            assert result["profit"] == "455.00" and result["covered"] == 1
            assert pok.get_deals.await_count == 2
            response = await client.patch(base + "/costs/deal/deal", headers=headers, json=values(purchasePrice="300"))
            assert response.status == 200
            assert (await response.json())["source"] == "deal"
            result = await (await client.get(base, headers=headers)).json()
            assert result["profit"] == "405.00"
            assert (await client.patch(base + "/costs/deal/foreign", headers=headers, json=values())).status == 404
            assert (await client.get(base + "/costs/deal/in", headers=headers)).status == 404
            assert (await client.patch(base + "/costs/deal/deal", headers=headers, json=values(categoryCommission="110"))).status == 400
    finally:
        await engine.dispose()


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_browser_calculation_matches_backend():
    js = Path(__file__).resolve().parents[1] / "app" / "miniapp_static" / "assets" / "desk.js"
    script = r"""
      const fs = require('fs'), vm = require('vm');
      const source = fs.readFileSync(process.argv[1], 'utf8');
      const funcs = source.slice(source.indexOf('function profitUnits('), source.indexOf('function profitMoney('));
      const context = vm.createContext({});
      vm.runInContext(funcs, context);
      console.log(JSON.stringify(JSON.parse(process.argv[2]).map(v=>context.profitEstimate(v))));
    """
    cases = [values(salePrice="500"), values(salePrice="500.01"), values(salePrice="1", purchasePrice="0"),
             values(premiumMode="none"), values(premiumMode="manual", premiumPrice="123.45")]
    result = subprocess.run(["node", "-e", script, str(js), json.dumps(cases)], capture_output=True, text=True, check=True)
    expected = [estimate((cost := read_costs(v, scope="deal")).sale, cost) for v in cases]
    assert json.loads(result.stdout) == expected


@pytest.mark.asyncio
async def test_analytics_pagination_limit_is_explicit():
    from app.profit_analytics import MAX_PAGES, ProfitAnalytics
    calls = 0

    async def get_deals(**kwargs):
        nonlocal calls
        calls += 1
        return NS(deals=[], page_info=NS(has_next_page=True, end_cursor=f"page{calls}"))

    analytics = ProfitAnalytics(None)
    client = NS(get_deals=get_deals)
    snapshot = await analytics.sales("account", client)
    assert snapshot.partial and calls == MAX_PAGES
    assert await analytics.sales("account", client) is snapshot
    assert calls == MAX_PAGES
