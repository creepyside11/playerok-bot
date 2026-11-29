"""Private-chat and operator-only guard for public deployments."""
from __future__ import annotations

import os
from typing import Any

from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Message

# These routes change the shared installation, not per-account preferences.
_OPERATOR_CALLBACKS = {
    "plugins:tools_hub", "plugins:reload", "plugins:upload", "plugins:upload_warning",
    "plugins:upload_confirm", "plugins:ai_builder",
}
_OPERATOR_PREFIXES = (
    "plugincatalog:install:", "plugincatalog:source:", "plugin:delete:", "ai_builder:",
)
_OPERATOR_STATES = ("PluginUpload:", "AIPluginBuilderState:")


def operator_ids(raw: str | None = None) -> frozenset[int]:
    value = os.getenv("BOT_ADMIN_IDS", "") if raw is None else raw
    result = set()
    for part in value.split(","):
        part = part.strip()
        if part.isascii() and part.isdecimal() and len(part) <= 19 and 0 < int(part) < 2**63:
            result.add(int(part))
    return frozenset(result)


def operator_callback(data: str | None) -> bool:
    data = data or ""
    return data in _OPERATOR_CALLBACKS or data.startswith(_OPERATOR_PREFIXES)


def operator_state(state: str | None) -> bool:
    return bool(state and state.startswith(_OPERATOR_STATES))


class PrivateBotGuard(BaseMiddleware):
    def __init__(self, operators: frozenset[int]):
        self.operators = operators

    async def __call__(self, handler: Any, event: Message | CallbackQuery, data: dict[str, Any]) -> Any:
        message = event.message if isinstance(event, CallbackQuery) else event
        user = event.from_user
        if message is None or message.chat.type != ChatType.PRIVATE or not user:
            if isinstance(event, CallbackQuery):
                await event.answer("Откройте личный чат с ботом.", show_alert=True)
            elif isinstance(event, Message) and (event.text or "").startswith(("/start", "/menu", "/help")):
                await event.answer("Панель продавца работает только в личном чате с ботом.")
            return None
        if user.id not in self.operators:
            if isinstance(event, CallbackQuery) and operator_callback(event.data):
                await event.answer("Управление установкой плагинов доступно только владельцу бота.", show_alert=True)
                return None
            state = data.get("state")
            current = data.get("raw_state")
            if isinstance(event, Message) and operator_state(current):
                if state is not None:
                    await state.clear()
                await event.answer("Эта операция доступна только владельцу бота. Откройте /menu.")
                return None
        return await handler(event, data)
