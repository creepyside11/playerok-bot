from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.accounts_manager import UniversalGame, UniversalAccountStock, UniversalAccountLotRule
from app.db import init_db, make_engine, make_session_factory
from app.miniapp import MiniApp
from app.models import TelegramUser, PlayerokAccount
from app.plugin_system import PluginManager, PluginSpec
from tests.test_miniapp import TOKEN, authorize


@pytest.mark.asyncio
async def test_universal_summary_is_scoped_and_never_returns_access_data(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/plugin.db")
    await init_db(engine)
    db = make_session_factory(engine)
    try:
        async with db() as session:
            session.add_all([TelegramUser(id=101), TelegramUser(id=102)])
            await session.flush()
            accounts = [PlayerokAccount(tg_user_id=i, playerok_user_id=str(i), username="test",
                cookies_encrypted="private", user_agent="test") for i in (101, 102)]
            session.add_all(accounts)
            await session.flush()
            for account in accounts:
                game = UniversalGame(account_id=account.id, title=f"Категория {account.tg_user_id}", slug=f"cat-{account.tg_user_id}")
                session.add(game)
                await session.flush()
                session.add(UniversalAccountStock(account_id=account.id, game_id=game.id,
                    login="sensitive-login", password_encrypted="sensitive-password"))
                session.add(UniversalAccountLotRule(account_id=account.id, game_id=game.id,
                    lot_id="lot", lot_title="Товар", delivery_template="sensitive-template"))
            await session.commit()
        plugins = PluginManager(db)
        plugins.plugins["universal_accounts"] = PluginSpec(
            "universal_accounts", "Универсальная выдача", "1.0", "Описание", "Тест",
            {"notify": {"name": "Уведомления", "type": "bool", "default": True, "description": "Описание"},
             "api_key": {"type": "str", "default": "sensitive-key"}}, ModuleType("universal"),
        )
        app = MiniApp(db, NS(get_client=AsyncMock()), plugins, TOKEN).create_app()
        async with TestClient(TestServer(app)) as client:
            base = f"/api/accounts/{accounts[0].id}/plugins"
            result = await client.get(base + "/universal_accounts/summary", headers=authorize())
            assert result.status == 200
            data = await result.json()
            assert len(data["games"]) == 1 and data["games"][0]["title"] == "Категория 101"
            assert data["games"][0]["available"] == 1
            assert len(data["rules"]) == 1
            assert "sensitive" not in str(data)
            result = await client.get(f"/api/accounts/{accounts[1].id}/plugins/universal_accounts/summary", headers=authorize())
            assert result.status == 404
            result = await client.get(base, headers=authorize())
            data = await result.json()
            field = data["items"][0]["fields"]
            assert field[0]["label"] == "Уведомления" and field[0]["description"] == "Описание"
            assert field[1]["secret"] and "default" not in field[1] and "value" not in field[1]
    finally:
        await engine.dispose()
