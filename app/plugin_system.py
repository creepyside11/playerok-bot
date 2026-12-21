from __future__ import annotations

import asyncio
import html
import importlib.util
import inspect
import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models import PlayerokAccount, PluginState
from .telegram_plugin_runtime import ExternalAPI, TelethonManager


logger = logging.getLogger(__name__)
_PLUGIN_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,32}$")


@dataclass(slots=True)
class PluginSpec:
    id: str
    name: str
    version: str
    description: str
    author: str
    settings: dict[str, dict[str, Any]]
    module: ModuleType
    filename: str = ""

    @property
    def hooks(self) -> list[str]:
        return [
            name for name in (
                "on_load", "on_unload", "on_message", "on_deal", "on_command", "on_action", "on_schedule"
            )
            if hasattr(self.module, name)
        ]

    def defaults(self) -> dict[str, Any]:
        return {key: meta.get("default") for key, meta in self.settings.items()}


@dataclass(slots=True)
class PluginContext:
    account: PlayerokAccount
    client: Any
    bot: Any
    db: async_sessionmaker[AsyncSession]
    config: dict[str, Any]
    telethon: TelethonManager | None = None
    external_api: ExternalAPI | None = None
    cipher: Any = None

    async def send_chat(self, chat_id: str, text: str) -> Any:
        return await self.client.send_message(str(chat_id), str(text), mark_chat_as_read=True)

    async def notify(self, text: str, reply_markup: Any = None) -> Any:
        try:
            return await self.bot.send_message(
                self.account.tg_user_id,
                str(text),
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except Exception:
            return await self.bot.send_message(
                self.account.tg_user_id,
                str(text),
                reply_markup=reply_markup,
            )

    async def notify_pinned(self, text: str, reply_markup: Any = None) -> Any:
        """Отправить продавцу сообщение и закрепить его в чате с ботом."""
        message = await self.notify(text, reply_markup)
        message_id = getattr(message, "message_id", None)
        if not message_id:
            return message
        try:
            await self.bot.pin_chat_message(
                self.account.tg_user_id, message_id, disable_notification=False,
            )
        except Exception as exc:
            logger.warning("Не удалось закрепить сообщение продавца (%s)", type(exc).__name__)
        return message

    async def call_seller(self, chat_id: str, *, buyer: str = "", question: str = "") -> None:
        """Позвать продавца: крупное сообщение в Telegram, закреплённое в чате."""
        lines = [
            "🚨🚨🚨🚨🚨🚨🚨🚨🚨🚨",
            "🚨  <b>НУЖЕН ПРОДАВЕЦ</b>  🚨",
            "🚨🚨🚨🚨🚨🚨🚨🚨🚨🚨",
            "",
            f"👤 Покупатель: <b>{html.escape(buyer or 'Покупатель')}</b>",
            f"💬 Чат: <code>{html.escape(str(chat_id))}</code>",
        ]
        if question:
            lines += ["", f"❓ Вопрос: <i>{html.escape(question[:900])}</i>"]
        lines += ["", "Ответьте покупателю в Playerok — сообщение закреплено, пока вы не разберёте заказ."]
        await self.notify_pinned("\n".join(lines))

    async def get_item(self, item_id: str) -> Any:
        """Получить полную информацию о товаре Playerok."""
        return await self.client.get_item(item_id)

    async def get_deal(self, deal_id: str) -> Any:
        """Получить полную информацию о сделке Playerok."""
        if hasattr(self.client, "get_deal"):
            return await self.client.get_deal(deal_id)
        return await self.client.call("get_deal", deal_id=deal_id)

    async def update_deal(self, deal_id: str, new_status: Any) -> Any:
        """Обновить статус сделки на Playerok (например, SENT / выполнен)."""
        if hasattr(self.client, "update_deal"):
            return await self.client.update_deal(deal_id, new_status)
        return await self.client.call("update_deal", deal_id=deal_id, new_status=new_status)

    async def update_item(
        self,
        item_id: str,
        name: str | None = None,
        price: int | None = None,
        description: str | None = None,
        add_attachments: list[str | bytes] | None = None,
        remove_attachments: list[str] | None = None,
    ) -> Any:
        """Обновить название, цену, описание или фотографии товара."""
        return await self.client.update_item(
            item_id=item_id,
            name=name,
            price=price,
            description=description,
            add_attachments=add_attachments,
            remove_attachments=remove_attachments,
        )

    async def create_item(
        self,
        game_category_id: str,
        obtaining_type_id: str,
        name: str,
        price: int,
        description: str,
        options: Any = None,
        data_fields: Any = None,
        attachments: list[str | bytes] | None = None,
    ) -> Any:
        """Создать новый лот (товар) на Playerok."""
        return await self.client.create_item(
            game_category_id=game_category_id,
            obtaining_type_id=obtaining_type_id,
            name=name,
            price=price,
            description=description,
            options=options or {},
            data_fields=data_fields or [],
            attachments=attachments or [],
        )


class PluginManager:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        plugin_dir: str | Path = "plugins",
        catalog_dir: str | Path = "plugin_catalog",
    ) -> None:
        self.db = session_factory
        self.plugin_dir = Path(plugin_dir)
        self.catalog_dir = Path(catalog_dir)
        self.plugins: dict[str, PluginSpec] = {}
        self.load_errors: dict[str, str] = {}
        self._state_lock = asyncio.Lock()
        self.telethon = TelethonManager()
        self.external_api: ExternalAPI | None = None
        self.cipher: Any = None

    def set_cipher(self, cipher: Any) -> None:
        self.cipher = cipher

    def set_external_api(self, api: ExternalAPI) -> None:
        self.external_api = api

    def documentation(self) -> str:
        return (Path(__file__).resolve().parent.parent / "docs" / "PLUGINS_FOR_AI.md").read_text(encoding="utf-8")

    def plugin_source(self, plugin: PluginSpec) -> bytes:
        return (self.plugin_dir / plugin.filename).read_bytes()

    def catalog_plugins(self) -> list[PluginSpec]:
        catalog = PluginManager(self.db, self.catalog_dir, self.catalog_dir)
        catalog.load()
        return catalog.ordered()

    def install_catalog(self, plugin_id: str) -> PluginSpec:
        source = next((path for path in self.catalog_dir.glob("*.py") if path.stem == plugin_id), None)
        if source is None:
            raise ValueError("Плагин не найден в каталоге")
        return self.install(source.name, source.read_bytes())

    def uninstall(self, plugin_id: str) -> None:
        plugin = self.plugins.get(plugin_id)
        if not plugin:
            return
        target = self.plugin_dir / plugin.filename
        if target.exists():
            target.unlink()
        self.plugins.pop(plugin_id, None)
        self.load()

    def load(self) -> None:
        self.plugins.clear()
        self.load_errors.clear()
        self.plugin_dir.mkdir(parents=True, exist_ok=True)
        for path in sorted(self.plugin_dir.glob("*.py")):
            if path.name.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(f"playerok_plugins.{path.stem}", path)
                if spec is None or spec.loader is None:
                    raise RuntimeError("cannot create module spec")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                meta = getattr(module, "PLUGIN_META", None)
                if not isinstance(meta, dict):
                    raise ValueError("PLUGIN_META must be a dict")
                plugin_id = str(meta.get("id") or path.stem)
                if not _PLUGIN_ID_RE.fullmatch(plugin_id):
                    raise ValueError("PLUGIN_META.id содержит недопустимые символы")
                settings = meta.get("settings") or {}
                if not isinstance(settings, dict):
                    raise ValueError("PLUGIN_META.settings must be a dict")
                normalized = {str(k): dict(v or {}) for k, v in settings.items()}
                self.plugins[plugin_id] = PluginSpec(
                    id=plugin_id,
                    name=str(meta.get("name") or plugin_id),
                    version=str(meta.get("version") or "1.0.0"),
                    description=str(meta.get("description") or ""),
                    author=str(meta.get("author") or "unknown"),
                    settings=normalized,
                    module=module,
                    filename=path.name,
                )
            except Exception as exc:
                self.load_errors[path.name] = str(exc)
                logger.exception("Failed to load plugin %s", path)

    def install(self, filename: str, content: bytes) -> PluginSpec:
        path_name = Path(filename).name
        if not path_name.endswith(".py") or path_name.startswith("_"):
            raise ValueError("Нужен Python-файл с расширением .py")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+\.py", path_name):
            raise ValueError("Недопустимое имя файла")
        if len(content) > 256 * 1024:
            raise ValueError("Плагин слишком большой (максимум 256 КБ)")
        path = self.plugin_dir / path_name
        with tempfile.NamedTemporaryFile(dir=self.plugin_dir, prefix=f".{path.stem}.", suffix=".tmp", delete=False) as temp:
            temp.write(content)
            temp_path = Path(temp.name)
        temp_path.replace(path)
        self.load()
        plugin_id = path.stem
        plugin = self.plugins.get(plugin_id)
        if plugin is None:
            raise ValueError(self.load_errors.get(path_name, "Плагин не загрузился"))
        return plugin

    def ordered(self) -> list[PluginSpec]:
        return sorted(self.plugins.values(), key=lambda x: x.name.casefold())

    def by_index(self, index: int) -> PluginSpec | None:
        items = self.ordered()
        return items[index] if 0 <= index < len(items) else None

    async def resolved_state(self, account_id: Any, plugin: PluginSpec) -> tuple[bool, dict[str, Any]]:
        async with self.db() as session:
            row = await session.scalar(select(PluginState).where(PluginState.account_id == account_id, PluginState.plugin_id == plugin.id))
        config = plugin.defaults()
        if row and isinstance(row.config, dict):
            config.update(row.config)

        if row and (row.enabled_explicit or row.enabled):
            return row.enabled, config

        # Умный fallback: если плагин встроенный (например gmail_seller, telegram_accounts, universal_accounts)
        # и у него в базе есть активные привязанные правила (лоты), считаем его активным
        if plugin.id == "gmail_seller":
            try:
                from .gmail_accounts_manager import GmailLotRule
                async with self.db() as session:
                    has_rules = await session.scalar(
                        select(func.count(GmailLotRule.id)).where(
                            GmailLotRule.account_id == account_id,
                            GmailLotRule.enabled.is_(True),
                        )
                    )
                if has_rules and has_rules > 0:
                    return True, config
            except Exception:
                pass
        elif plugin.id == "telegram_accounts":
            try:
                from .telegram_accounts_manager import TelegramAccountLotRule
                async with self.db() as session:
                    has_rules = await session.scalar(
                        select(func.count(TelegramAccountLotRule.id)).where(
                            TelegramAccountLotRule.account_id == account_id,
                            TelegramAccountLotRule.enabled.is_(True),
                        )
                    )
                if has_rules and has_rules > 0:
                    return True, config
            except Exception:
                pass
        elif plugin.id == "universal_accounts":
            try:
                from .accounts_manager import UniversalAccountLotRule
                async with self.db() as session:
                    has_rules = await session.scalar(
                        select(func.count(UniversalAccountLotRule.id)).where(
                            UniversalAccountLotRule.account_id == account_id,
                            UniversalAccountLotRule.enabled.is_(True),
                        )
                    )
                if has_rules and has_rules > 0:
                    return True, config
            except Exception:
                pass
        elif plugin.id == "supercell_seller":
            try:
                from .supercell_manager import SupercellLotRule
                async with self.db() as session:
                    has_rules = await session.scalar(
                        select(func.count(SupercellLotRule.id)).where(
                            SupercellLotRule.account_id == account_id,
                            SupercellLotRule.enabled.is_(True),
                        )
                    )
                if has_rules and has_rules > 0:
                    return True, config
            except Exception:
                pass
        elif plugin.id == "roblox_vc_seller":
            try:
                from .roblox_vc_manager import RobloxLotRule
                async with self.db() as session:
                    has_rules = await session.scalar(
                        select(func.count(RobloxLotRule.id)).where(
                            RobloxLotRule.account_id == account_id,
                            RobloxLotRule.enabled.is_(True),
                        )
                    )
                if has_rules and has_rules > 0:
                    return True, config
            except Exception:
                pass

        return bool(row.enabled) if row else False, config

    async def configure_state(
        self,
        account_id: Any,
        plugin: PluginSpec,
        *,
        enabled: bool | None = None,
        values: dict[str, Any] | None = None,
    ) -> None:
        async with self._state_lock, self.db() as session:
            row = await session.scalar(
                select(PluginState).where(
                    PluginState.account_id == account_id, PluginState.plugin_id == plugin.id
                ).with_for_update()
            )
            if row is None:
                row = PluginState(
                    account_id=account_id, plugin_id=plugin.id,
                    enabled=False, config=plugin.defaults(),
                )
                session.add(row)
            if enabled is True and not row.enabled and plugin.id == "paind_tokens":
                from .paind_tokens import PaindRule, now
                await session.execute(update(PaindRule).where(
                    PaindRule.account_id == account_id, PaindRule.enabled.is_(True)
                ).values(bound_at=now()))
            if enabled is not None:
                row.enabled = enabled
                row.enabled_explicit = True
            if values:
                row.config = {**(row.config or {}), **values}
            await session.commit()

    async def set_enabled(self, account_id: Any, plugin: PluginSpec, enabled: bool) -> None:
        await self.configure_state(account_id, plugin, enabled=enabled)

    async def set_setting(self, account_id: Any, plugin: PluginSpec, key: str, value: Any) -> None:
        await self.configure_state(account_id, plugin, values={key: value})

    async def count_enabled(self, account_id: Any) -> int:
        total = 0
        for plugin in self.ordered():
            enabled, _ = await self.resolved_state(account_id, plugin)
            total += int(enabled)
        return total

    async def dispatch_message(self, account: PlayerokAccount, client: Any, bot: Any, chat: Any, message: Any) -> None:
        await self._dispatch("on_message", account, client, bot, chat, message)

    async def dispatch_deal(self, account: PlayerokAccount, client: Any, bot: Any, deal: Any) -> bool:
        return await self._dispatch("on_deal", account, client, bot, deal)

    async def dispatch_deal_changed(self, account: PlayerokAccount, client: Any, bot: Any, deal: Any, previous_status: str | None) -> None:
        await self._dispatch("on_deal_changed", account, client, bot, deal, previous_status)

    async def dispatch_review(self, account: PlayerokAccount, client: Any, bot: Any, review: Any) -> None:
        await self._dispatch("on_review", account, client, bot, review)

    async def dispatch_command(self, account: PlayerokAccount, client: Any, bot: Any, command: str, args: list[str]) -> None:
        await self._dispatch("on_command", account, client, bot, command, args)

    async def dispatch_action(
        self,
        account: PlayerokAccount,
        client: Any,
        bot: Any,
        action: str,
        payload: dict[str, Any],
    ) -> None:
        await self._dispatch("on_action", account, client, bot, action, payload)

    async def dispatch_schedule(self, account: PlayerokAccount, client: Any, bot: Any) -> None:
        await self._dispatch("on_schedule", account, client, bot)

    async def _paind_claimed(self, account: PlayerokAccount, deal: Any) -> bool:
        from .paind_tokens import PaindReceipt, ident
        did = ident(getattr(deal, "id", None))
        if not did:
            return False
        async with self.db() as session:
            return (await session.get(PaindReceipt, (account.id, did))) is not None

    async def _dispatch(self, hook_name: str, account: PlayerokAccount, client: Any, bot: Any, *args: Any) -> bool:
        handled = False
        ordered = self.ordered()
        delivery_hook = hook_name in ("on_deal", "on_deal_changed")
        if delivery_hook:
            # Paind's exact, account-scoped binding reserves delivery for this deal.
            ordered = sorted(ordered, key=lambda spec: spec.id != "paind_tokens")
            if "paind_tokens" not in self.plugins and args and await self._paind_claimed(account, args[0]):
                return True
        for plugin in ordered:
            hook = getattr(plugin.module, hook_name, None)
            deal_fallback = False
            # Also check alternative names from contract:
            if not hook and hook_name == "on_deal_changed":
                hook = getattr(plugin.module, "BIND_TO_DEAL_CHANGED", None)
                if isinstance(hook, list) and hook:
                    hook = hook[0]
                elif not callable(hook):
                    hook = None
                # If plugin has on_deal but not on_deal_changed, fallback for active/paid deals
                if not hook and hasattr(plugin.module, "on_deal"):
                    deal_obj = args[0] if args else None
                    deal_status = getattr(deal_obj, "status", None)
                    status_name = getattr(deal_status, "name", "")
                    if status_name in ("PAID", "PENDING"):
                        hook = plugin.module.on_deal
                        deal_fallback = True
            elif not hook and hook_name == "on_review":
                hook = getattr(plugin.module, "BIND_TO_NEW_REVIEW", None)
                if isinstance(hook, list) and hook:
                    hook = hook[0]
                elif not callable(hook):
                    hook = None
            if not hook:
                continue
            enabled, config = await self.resolved_state(account.id, plugin)
            if not enabled:
                if delivery_hook and plugin.id == "paind_tokens" and args and await self._paind_claimed(account, args[0]):
                    return True
                continue
            ctx = PluginContext(account, client, bot, self.db, config, self.telethon, self.external_api, self.cipher)
            try:
                call_args = (ctx, args[0]) if deal_fallback else (ctx, *args)
                if inspect.iscoroutinefunction(hook):
                    result = await hook(*call_args)
                else:
                    result = await asyncio.to_thread(hook, *call_args)
                if plugin.id == "paind_tokens" and hook_name in ("on_deal", "on_deal_changed") and result is True:
                    return True
                handled |= result is True
            except Exception:
                logger.exception("Plugin %s failed", plugin.id)
        return handled
