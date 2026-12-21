from __future__ import annotations

import asyncio
import contextlib
import logging

import httpx
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ErrorEvent, MenuButtonWebApp, WebAppInfo

from app.config import Settings
from app.bot_access import PrivateBotGuard, operator_ids
from app.bot_dashboard import create_dashboard_router, configure_bot_commands
from app.crypto import SecretCipher
from app.db import init_db_with_retry, make_engine, make_session_factory
from app.advanced_handlers import configure_advanced
from app.emerald_promo_ui import router as emerald_promo_router
from app.items_manager_ui import router as items_manager_router
from app.roblox_ui import router as roblox_router
from app.supercell_ui import router as supercell_router
from app.telegram_accounts_ui import router as telegram_accounts_router
from app.gmail_accounts_ui import router as gmail_accounts_router
from app.accounts_ui import router as universal_accounts_router
from app.bot_store_ui import router as bot_store_router
from app.kosell_ui import router as kosell_router
from app.autosmm_ui import router as autosmm_router
from app.paind_tokens_ui import router as paind_tokens_router
from app.handlers import Services, configure_handlers
from app.withdrawal_ui import router as withdrawal_router
from app.miniapp import start_miniapp
from app.playerok import EmailAuthClient, PlayerokGateway
from app.plugin_system import PluginManager
from app.telegram_plugin_runtime import ExternalAPI
from app.worker import WorkerManager


async def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    engine = make_engine(settings.database_url)
    try:
        await init_db_with_retry(engine)
    except BaseException:
        await engine.dispose()
        raise
    session_factory = make_session_factory(engine)

    cipher = SecretCipher(settings.bot_token)
    gateway = PlayerokGateway(cipher)
    email_auth = EmailAuthClient()

    plugin_manager = PluginManager(session_factory)
    plugin_manager.set_cipher(cipher)
    plugin_manager.load()

    bot = Bot(settings.bot_token)
    http_client = httpx.AsyncClient(timeout=30)
    plugin_manager.set_external_api(ExternalAPI(http_client))
    dispatcher = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
    guard = PrivateBotGuard(operator_ids())
    dispatcher.message.outer_middleware(guard)
    dispatcher.callback_query.outer_middleware(guard)
    dispatcher.include_router(create_dashboard_router(session_factory, gateway, plugin_manager))
    dispatcher.include_router(configure_advanced(plugin_manager))
    dispatcher.include_router(emerald_promo_router)
    dispatcher.include_router(telegram_accounts_router)
    dispatcher.include_router(gmail_accounts_router)
    dispatcher.include_router(universal_accounts_router)
    dispatcher.include_router(supercell_router)
    dispatcher.include_router(roblox_router)
    dispatcher.include_router(bot_store_router)
    dispatcher.include_router(kosell_router)
    dispatcher.include_router(autosmm_router)
    dispatcher.include_router(paind_tokens_router)
    from app.ai_manager_ui import router as ai_manager_router, set_plugin_manager as set_ai_plugin_manager
    set_ai_plugin_manager(plugin_manager)
    dispatcher.include_router(ai_manager_router)
    dispatcher.include_router(items_manager_router)
    dispatcher.include_router(withdrawal_router)
    dispatcher.include_router(
        configure_handlers(Services(session_factory, gateway, cipher, email_auth))
    )

    worker = WorkerManager(
        bot=bot,
        session_factory=session_factory,
        gateway=gateway,
        cipher=cipher,
        poll_interval=settings.poll_interval,
        plugin_manager=plugin_manager,
    )
    worker_task = None
    web_runner = None

    @dispatcher.startup()
    async def register_commands(bot: Bot) -> None:
        try:
            await configure_bot_commands(bot)
        except TelegramAPIError as exc:
            logging.getLogger("bot").warning("Не удалось обновить команды: %s", type(exc).__name__)

    @dispatcher.startup()
    async def configure_miniapp_button(bot: Bot) -> None:
        if not settings.mini_app_url:
            return
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Панель продавца", web_app=WebAppInfo(url=settings.mini_app_url),
            ))
        except TelegramAPIError as exc:
            logging.getLogger("bot").warning("Не удалось обновить кнопку Mini App: %s", type(exc).__name__)

    @dispatcher.errors()
    async def handle_update_error(event: ErrorEvent) -> None:
        # Не даём одному сбойному апдейту уронить polling: логируем тип ошибки без данных запроса
        # и мягко сообщаем пользователю, что запрос не выполнен.
        logging.getLogger("bot").error(
            "Unhandled update error: %s", type(event.exception).__name__
        )
        update = event.update
        try:
            if update.callback_query is not None:
                await update.callback_query.answer(
                    "Произошла ошибка. Попробуйте ещё раз.", show_alert=True
                )
            elif update.message is not None:
                await update.message.answer("Произошла ошибка. Попробуйте ещё раз.")
        except Exception:
            pass

    try:
        web_runner = await start_miniapp(settings, session_factory, gateway, plugin_manager, bot_profile=bot.me)
        worker_task = asyncio.create_task(worker.run(), name="playerok-worker")
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types(), tasks_concurrency_limit=48)
    finally:
        worker.stop()
        if worker_task is not None:
            worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker_task
        if web_runner is not None:
            await web_runner.cleanup()
        try:
            # Закрываем кешированные клиенты Telethon, чтобы не оставлять сокеты.
            from app.telegram_accounts_manager import reset_telethon_cache

            await reset_telethon_cache()
        except Exception:
            pass
        await bot.session.close()
        await http_client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
