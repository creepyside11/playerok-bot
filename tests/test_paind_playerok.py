from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app import paind_tokens as paind
from app import paind_tokens_ui as ui
from app.db import init_db, make_engine, make_session_factory
from app.models import PlayerokAccount, TelegramUser
from app.plugin_system import PluginManager
from playerokapi.enums import ItemDealDirections, ItemDealStatuses, ItemStatuses


class TestCipher:
    __test__ = False
    def encrypt(self, value):
        return "mock-cipher:" + value[::-1]

    def decrypt(self, value):
        assert value.startswith("mock-cipher:")
        return value[12:][::-1]


def deal(did="d1", lot="lot-1", buyer="buyer", chat="chat-1", status=ItemDealStatuses.PAID, direction=ItemDealDirections.OUT, created=None, owner="seller"):
    return NS(id=did, item=NS(id=lot, user=NS(id=owner)), user=NS(id=buyer), chat=NS(id=chat), created_at=created or paind.now(), direction=direction, status=status)


@pytest_asyncio.fixture
async def setup(tmp_path, monkeypatch):
    eng = make_engine(f"sqlite+aiosqlite:///{tmp_path}/paind-test.sqlite")
    await init_db(eng)
    db = make_session_factory(eng)
    async with db() as session:
        session.add_all([TelegramUser(id=1), TelegramUser(id=2)])
        await session.flush()
        seller = PlayerokAccount(tg_user_id=1, username="seller", playerok_user_id="seller", cookies_encrypted="fixture", user_agent="fixture")
        other = PlayerokAccount(tg_user_id=2, username="other", playerok_user_id="other", cookies_encrypted="fixture", user_agent="fixture")
        session.add_all([seller, other])
        await session.flush()
        session.add(paind.PaindRule(account_id=seller.id, lot_id="lot-1", lot_title="Paind", tokens=60_000_000, bound_at=paind.now()-timedelta(days=1), enabled=True, auto_sent=True))
        await session.commit()
    fake = NS(create=AsyncMock(return_value=("key-1", "fixture-key-value123", 60_000_000)), topup=AsyncMock(return_value=120_000_000))
    monkeypatch.setattr(paind, "gateway", AsyncMock(return_value=fake))
    orders = {}
    async def get_deal(key):
        return orders.get(key)
    ctx = NS(account=seller, db=db, cipher=TestCipher(), get_deal=get_deal,
             send_chat=AsyncMock(return_value=NS(id="message-1")), notify=AsyncMock(),
             update_deal=AsyncMock(side_effect=lambda did, status: NS(id=did,status=status)))
    try:
        yield db, seller, other, fake, ctx, orders
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_first_purchase_and_replayed_order(setup):
    db, seller, _, api, ctx, orders = setup
    orders["d1"] = deal()
    assert await paind.on_deal(ctx, orders["d1"]) is True
    assert await paind.on_deal(ctx, orders["d1"]) is True
    api.create.assert_awaited_once_with("seller","buyer","d1",60_000_000)
    api.topup.assert_not_awaited()
    ctx.send_chat.assert_awaited_once()
    ctx.update_deal.assert_awaited_once_with("d1",ItemDealStatuses.SENT)
    chat, text = ctx.send_chat.call_args.args
    assert chat == "chat-1" and "\nfixture-key-value123\n" in text
    assert all(s in text for s in ("Ключ готов","60 000 000","https://paindtokens.top")) and "Расчёт" not in text
    async with db() as s:
        r = await s.get(paind.PaindReceipt, (seller.id,"d1"))
        w = await s.get(paind.PaindWallet, (seller.id,"buyer"))
        assert r.state=="delivered" and w.busy is None
        assert "fixture-key-value123" not in w.encrypted_key


@pytest.mark.asyncio
async def test_repeat_paid_deal_same_wallet(setup):
    _, _, _, api, ctx, orders = setup
    orders.update(d1=deal(),d2=deal(did="d2"))
    for d in orders.values():
        assert await paind.on_deal(ctx,d) is True
    api.create.assert_awaited_once()
    api.topup.assert_awaited_once_with("key-1","fixture-key-value123",60_000_000)
    assert ctx.send_chat.await_count==2
    text=ctx.send_chat.call_args.args[1]
    assert "Баланс пополнен" in text and "120 000 000" in text and "fixture-key-value123" not in text


@pytest.mark.parametrize("changes", [
    {"status":ItemDealStatuses.ROLLED_BACK},
    {"direction":ItemDealDirections.IN},
    {"created":paind.now()-timedelta(days=3)},
    {"owner":"foreign"},
    {"buyer":"seller"},
])
@pytest.mark.asyncio
async def test_no_issue_for_unqualified_deals(setup,changes):
    _, _, _, api, ctx, orders = setup
    orders["d1"]=deal(**changes)
    assert await paind.on_deal(ctx,orders["d1"]) is True
    api.create.assert_not_awaited()
    ctx.send_chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_unmatched_and_other_seller_are_not_claimed(setup):
    _, _, other, api, ctx, orders = setup
    orders["d1"]=deal(lot="not-bound")
    assert await paind.on_deal(ctx,orders["d1"]) is False
    ctx.account=other
    orders["d1"]=deal()
    assert await paind.on_deal(ctx,orders["d1"]) is False
    api.create.assert_not_awaited()


@pytest.mark.parametrize("fault,expected", [("credit","check_credit"),("message","check_notice"),("status","check_status")])
@pytest.mark.asyncio
async def test_external_ambiguity_never_retries(setup,fault,expected):
    db, seller, _, api, ctx, orders = setup
    orders["d1"]=deal()
    target={"credit":api.create,"message":ctx.send_chat,"status":ctx.update_deal}[fault]
    target.side_effect=TimeoutError("fixture")
    assert await paind.on_deal(ctx,orders["d1"]) is True
    assert await paind.on_deal(ctx,orders["d1"]) is True
    target.assert_awaited_once()
    api.create.assert_awaited_once()
    ctx.notify.assert_awaited_once()
    async with db() as s:
        rec=await s.get(paind.PaindReceipt,(seller.id,"d1"))
        assert rec.state==expected


@pytest.mark.asyncio
async def test_concurrent_replay(setup):
    import asyncio
    _, _, _, api, ctx, orders = setup
    orders["d1"]=deal()
    ans=await asyncio.gather(*[paind.on_deal(ctx,orders["d1"]) for _ in range(5)])
    assert all(ans)
    api.create.assert_awaited_once()
    ctx.send_chat.assert_awaited_once()


@pytest.mark.asyncio
async def test_bad_full_recipient_fails_closed(setup):
    _, _, _, api, ctx, orders = setup
    orders["d1"] = deal(chat="other-chat")
    assert await paind.on_deal(ctx,deal()) is True
    api.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_dispatch_exclusive_without_breaking_other_lots(setup,tmp_path):
    db, seller, _, _, _, _ = setup
    plugin_dir=tmp_path/"plugins"
    plugin_dir.mkdir()
    (plugin_dir/"paind_tokens.py").write_text("PLUGIN_META={'id':'paind_tokens','name':'ZZZ'}\nasync def on_deal(ctx,deal):\n ctx.client.events.append('paind'); return deal.claimed\n")
    (plugin_dir/"stock.py").write_text("PLUGIN_META={'id':'stock','name':'AAA'}\nasync def on_deal(ctx,deal):\n ctx.client.events.append('stock'); return False\n")
    manager=PluginManager(db,plugin_dir)
    manager.load()
    for spec in manager.ordered():
        await manager.configure_state(seller.id,spec,enabled=True)
    client=NS(events=[])
    assert await manager.dispatch_deal(seller,client,None,NS(claimed=True)) is True
    assert client.events==["paind"]
    client.events.clear()
    assert await manager.dispatch_deal(seller,client,None,NS(claimed=False)) is False
    assert client.events==["paind","stock"]


@pytest.mark.asyncio
async def test_native_lot_picker_uses_authenticated_account(monkeypatch,setup):
    _, seller, _, *_ = setup
    mock=NS(call=AsyncMock(return_value=NS(items=[NS(id="lot-1",name="Own",status=ItemStatuses.APPROVED,price=99),NS(id="*",name="Wildcard",status=ItemStatuses.APPROVED)],page_info=None)))
    service=NS(gateway=NS(get_client=AsyncMock(return_value=mock)))
    monkeypatch.setattr(ui,"svc",lambda:service)
    assert await ui.seller_lots(seller)==[("lot-1","Own","Активен","99 ₽")]
    service.gateway.get_client.assert_awaited_once_with(seller)
    mock.call.assert_awaited_once_with("get_my_items",statuses=list(ui.BINDABLE),count=24,after_cursor=None)


@pytest.mark.asyncio
async def test_reenable_does_not_pick_up_preexisting_paid_deals(setup):
    db, seller, _, api, ctx, orders = setup
    m = PluginManager(db, "plugins")
    m.load()
    before = deal()
    await m.configure_state(seller.id, m.plugins["paind_tokens"], enabled=True)
    orders["d1"] = before
    assert await paind.on_deal(ctx, before)
    api.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_receipt_keeps_existing_deal_owned_after_plugin_disabled(setup,tmp_path):
    db, seller, _, _, ctx, orders = setup
    orders["d1"] = deal()
    assert await paind.on_deal(ctx,orders["d1"])
    m = PluginManager(db, tmp_path/"no-plugins")
    m.load()
    assert await m.dispatch_deal(seller,NS(),None,orders["d1"])


@pytest.mark.asyncio
async def test_stale_picker_cannot_bind_other_account():
    state=NS(get_data=AsyncMock(return_value={"paind_account":"elsewhere","paind_nonce":"abcdef1234"}))
    call=NS(data="pdt:lot:abcdef1234:0",answer=AsyncMock())
    assert await ui.cached(call,state,NS(id="own"))==(None,None)
    call.answer.assert_awaited_once()
