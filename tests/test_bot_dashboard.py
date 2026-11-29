import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import Message, Update

from app.bot_access import PrivateBotGuard, operator_callback, operator_ids, operator_state
from app.bot_dashboard import Screen, Table, parse_calculator, create_dashboard_router
from app.db import init_db, make_engine, make_session_factory
from app.models import PlayerokAccount, TelegramUser
from app.profit_analytics import ProfitError


class CaptureSession(BaseSession):
    def __init__(self, reject_rich=False):
        super().__init__()
        self.calls = []
        self.reject_rich = reject_rich

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = method.__api_method__
        if self.reject_rich and (name == "sendRichMessage" or getattr(method, "rich_message", None)):
            raise TelegramBadRequest(method=method, message="Bad Request: unsupported rich message")
        if name in {"answerCallbackQuery", "setMyCommands"}:
            return True
        return Message(message_id=5, date=datetime.now(timezone.utc),
                       chat={"id": 101, "type": "private"}, text="ok").as_(bot)


def message(uid, text, chat_type="private"):
    return Update(update_id=1, message={
        "message_id": 1, "date": 1_700_000_000, "chat": {"id": uid if chat_type=="private" else -100, "type": chat_type},
        "from": {"id": uid, "is_bot": False, "first_name": "Demo"}, "text": text,
    })


def callback(uid, data, chat_type="private"):
    return Update(update_id=2, callback_query={
        "id": "callback", "from": {"id": uid, "is_bot": False, "first_name": "Demo"},
        "chat_instance": "instance", "data": data,
        "message": {"message_id": 5, "date": 1_700_000_000,
                    "chat": {"id": uid if chat_type=="private" else -100, "type": chat_type}, "text": "menu"},
    })


def test_native_table_and_escaped_compatibility():
    screen = Screen("Баланс <script>", "@shop", [Table(("Средства", "Сумма"), [("Доступно", "500 ₽")])])
    native = screen.rich().model_dump(mode="json", exclude_none=True)
    table = native["blocks"][-1]
    assert table["type"] == "table" and table["is_compact"] and table["is_striped"]
    assert table["cells"][0][0]["is_header"]
    assert table["cells"][1][1]["text"] == "500 ₽"
    assert "&lt;script&gt;" in screen.plain()


def test_calculator_modes():
    assert parse_calculator("500 150 20")[1]["profit"] == 20250
    assert parse_calculator("500 150 20 нет 6")[1]["profit"] == 22600
    assert parse_calculator("500 150 20 10 0")[1]["profit"] == 24000
    with pytest.raises(ProfitError):
        parse_calculator("500 150 102")


def test_owner_only_boundaries():
    assert operator_ids("123, 456, -9, invalid, 0") == frozenset({123,456})
    assert operator_callback("plugins:upload")
    assert operator_callback("plugincatalog:install:test:0")
    assert operator_callback("ai_builder:create")
    assert operator_callback("plugin:delete:test")
    assert not operator_callback("plugin:settings:2")
    assert operator_state("PluginUpload:file")
    assert not operator_state("Calculator:input")


@pytest.mark.asyncio
async def test_dispatch_native_fallback_and_account_isolation(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/dashboard.db")
    await init_db(engine)
    db = make_session_factory(engine)
    async with db() as s:
        users = [TelegramUser(id=101), TelegramUser(id=102)]
        s.add_all(users)
        await s.flush()
        own = PlayerokAccount(tg_user_id=101, playerok_user_id="own", username="DemoShop",
                              cookies_encrypted="unused", user_agent="test", settings={"notifications":{"new_deal":True},"custom":"keep"})
        foreign = PlayerokAccount(tg_user_id=102, playerok_user_id="other", username="ForeignShop",
                                  cookies_encrypted="unused", user_agent="test")
        s.add_all([own,foreign])
        await s.flush()
        users[0].active_account_id=own.id
        # Deliberately malformed stale pointer: it must not expose another user's account.
        users[1].active_account_id=own.id
        await s.commit()
    deals = [NS(id=f"d-{i}", direction="OUT", status="CONFIRMED",
                created_at=datetime.now(timezone.utc), item=NS(id="lot",name="Товар",price=500,user=NS(id="own")))
             for i in range(8)]
    client = NS(balance=AsyncMock(return_value={"available": "42", "pendingIncome":"15", "frozen":"2", "withdrawable":"40"}),
                get_deals=AsyncMock(return_value=NS(deals=deals,total_count=8,page_info=NS(has_next_page=False))),
                get_chats=AsyncMock(return_value=NS(total_count=4)),call=AsyncMock(return_value=NS(total_count=2)))
    gateway = NS(get_client=AsyncMock(return_value=client))
    plugins = NS(count_enabled=AsyncMock(return_value=2), ordered=lambda:[NS(name="Демо",id="demo")], resolved_state=AsyncMock(return_value=(True,{})))
    capture = CaptureSession()
    bot = Bot("12345:TEST-token", session=capture)
    dp = Dispatcher(storage=MemoryStorage(),events_isolation=SimpleEventIsolation())
    guard = PrivateBotGuard(frozenset({999}))
    dp.message.outer_middleware(guard)
    dp.callback_query.outer_middleware(guard)
    dp.include_router(create_dashboard_router(db,gateway,plugins))
    try:
        await dp.feed_update(bot,message(101,"/start"))
        rich = capture.calls[-1]
        assert rich.__api_method__ == "sendRichMessage"
        assert "DemoShop" in rich.rich_message.model_dump_json()
        assert "ForeignShop" not in rich.rich_message.model_dump_json()
        assert any(b.style=="success" for row in rich.reply_markup.inline_keyboard for b in row)
        await dp.feed_update(bot,message(101,"/balance"))
        assert "42 ₽" in capture.calls[-1].rich_message.model_dump_json()
        assert gateway.get_client.await_count == 1
        await dp.feed_update(bot,message(101,"/balance"))
        assert gateway.get_client.await_count == 1  # short-lived cache
        await dp.feed_update(bot,message(102,"/balance"))
        assert "DemoShop" not in capture.calls[-1].rich_message.model_dump_json()
        assert gateway.get_client.await_count == 1
        await dp.feed_update(bot,callback(101,"menu:notifications"))
        assert capture.calls[-1].__api_method__ == "editMessageText"
        assert "Включены" in capture.calls[-1].rich_message.model_dump_json()
        await dp.feed_update(bot,callback(101,"notify:new_deal"))
        assert "Выключены" in capture.calls[-1].rich_message.model_dump_json()
        async with db() as s:
            saved=await s.get(PlayerokAccount,own.id)
            assert saved.settings["custom"]=="keep"
            assert saved.settings["notifications"]["new_deal"] is False
        await dp.feed_update(bot,message(101,"/calc 500 150 20"))
        assert "202,5" in capture.calls[-1].rich_message.model_dump_json()
        assert capture.calls[-1].reply_markup.inline_keyboard[0][0].copy_text
        await dp.feed_update(bot,message(101,"/analytics"))
        report = capture.calls[-1].rich_message.model_dump_json()
        assert "4 000 ₽" in report and "Аналитика" in report
        await dp.feed_update(bot,callback(101,"dash:analytics:30:utc:daily"))
        native = capture.calls[-1].rich_message.model_dump(mode="json",exclude_none=True)
        tables = [x for x in native["blocks"] if x["type"]=="table"]
        assert len(tables[0]["cells"])==31
        await dp.feed_update(bot,message(101,"/orders"))
        assert any(b.disabled is not None for row in capture.calls[-1].reply_markup.inline_keyboard for b in row)
        await dp.feed_update(bot,callback(101,"dash:orders:1"))
        assert "2/2" in capture.calls[-1].rich_message.model_dump_json()
        await dp.feed_update(bot,callback(101,"menu:plugins"))
        assert "Демо" in capture.calls[-1].rich_message.model_dump_json()
        assert not any(b.callback_data=="plugins:tools_hub" for row in capture.calls[-1].reply_markup.inline_keyboard for b in row)
        await dp.feed_update(bot,callback(101,"plugins:upload"))
        assert capture.calls[-1].__api_method__ == "answerCallbackQuery"
        assert capture.calls[-1].show_alert
        before = gateway.get_client.await_count
        await dp.feed_update(bot,message(101,"/balance","group"))
        assert gateway.get_client.await_count == before
        await dp.feed_update(bot,callback(101,"menu:balance","group"))
        assert capture.calls[-1].__api_method__=="answerCallbackQuery"
        capture.reject_rich=True
        await dp.feed_update(bot,message(101,"/menu"))
        assert capture.calls[-1].__api_method__=="sendMessage"
        assert "DemoShop" in capture.calls[-1].text
        assert not any(b.style for row in capture.calls[-1].reply_markup.inline_keyboard for b in row)
    finally:
        await bot.session.close()
        await dp.storage.close()
        await engine.dispose()
