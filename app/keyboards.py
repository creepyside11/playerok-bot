from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .config import mini_app_url


def main_menu(*, private: bool = False) -> InlineKeyboardMarkup:
    def row(label: str, callback: str, style: str | None = None) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=label, callback_data=callback, style=style)

    rows = [
        [row("👤 Профиль", "menu:profile"), row("💰 Баланс", "menu:balance", "success")],
        [row("💬 Чаты", "menu:chats"), row("📦 Сделки", "menu:deals")],
        [row("📢 Товары", "menu:items"), row("📊 Аналитика", "dash:analytics:7:msk:summary", "primary")],
        [row("🧮 Калькулятор", "dash:calc"), row("⚙️ Ещё", "dash:more")],
    ]
    url = mini_app_url()
    if url and private:
        rows.append([InlineKeyboardButton(text="Открыть Mini App", web_app=WebAppInfo(url=url))])
    else:
        rows.append([row("Открыть Mini App", "menu:web")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_menu(target: str = "main") -> InlineKeyboardMarkup:
    # Полные callback-и (например "items:list" или "item:view:123") используем как есть,
    # а короткие имена разделов ("items", "delivery") превращаем в "menu:<раздел>".
    callback = target if ":" in target else f"menu:{target}"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=callback)]]
    )


def auth_method_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🍪 Cookie", callback_data="auth:cookie")],
        [InlineKeyboardButton(text="📧 Почта + код", callback_data="auth:email")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="flow:cancel")],
    ])


def delivery_mode_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Постоянный текст", callback_data="delivery_mode:static")],
        [InlineKeyboardButton(text="🔑 Склад (1 строка = 1 выдача)", callback_data="delivery_mode:stock")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="flow:cancel")],
    ])
