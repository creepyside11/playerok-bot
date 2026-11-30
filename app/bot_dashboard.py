"""Telegram-native seller dashboard; no dependency on the Mini App."""
from __future__ import annotations

import asyncio
import html
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand, BotCommandScopeAllPrivateChats, CallbackQuery, CopyTextButton, DisabledButton, InlineKeyboardButton,
    InlineKeyboardMarkup, InputRichBlockFooter, InputRichBlockParagraph,
    InputRichBlockSectionHeading, InputRichBlockTable, InputRichMessage,
    Message, RichBlockTableCell,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from playerokapi.enums import ChatTypes, ItemDealDirections
from .keyboards import main_menu
from .customer_crm import CustomerCRM, CrmError
from .bot_access import operator_ids
from .models import DEFAULT_SETTINGS, PlayerokAccount, TelegramUser
from .profit_analytics import ProfitAnalytics, ProfitError, estimate, format_units, read_costs


def clean(value: Any, limit: int = 90) -> str:
    text = " ".join(str(value if value is not None else "—").split())
    return text if len(text) <= limit else text[:limit-1] + "…"


def money(value: Any) -> str:
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            return "—"
        return f"{number:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00") + " ₽"
    except (InvalidOperation, ValueError, TypeError):
        return "—"


def btn(text: str, callback: str, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback, style=style)


def keyboard(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def legacy_markup(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    # Older Bot API servers do not accept color or disabled-button flags.
    rows = []
    for row in markup.inline_keyboard:
        rows.append([button.model_copy(update={
            "style": None, "disabled": None,
            **({"callback_data": "noop"} if button.disabled is not None else {}),
        }) for button in row])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back() -> list[InlineKeyboardButton]:
    return [btn("‹ Главное меню", "menu:main")]


@dataclass(frozen=True)
class Table:
    headers: tuple[str, ...]
    rows: list[tuple[Any, ...]]
    heading: str = ""


@dataclass
class Screen:
    title: str
    subtitle: str
    tables: list[Table]
    note: str = ""

    def rich(self) -> InputRichMessage:
        blocks: list[Any] = [InputRichBlockSectionHeading(text=self.title, size=2)]
        if self.subtitle:
            blocks.append(InputRichBlockParagraph(text=self.subtitle))
        for table in self.tables:
            if table.heading:
                blocks.append(InputRichBlockSectionHeading(text=table.heading, size=4))
            cells = [
                [RichBlockTableCell(text=clean(value), align="left" if i == 0 else "right",
                                    valign="middle", is_header=True) for i, value in enumerate(table.headers)]
            ]
            cells.extend([
                [RichBlockTableCell(text=clean(value), align="left" if i == 0 else "right", valign="middle")
                 for i, value in enumerate(row)]
                for row in table.rows[:30]
            ])
            blocks.append(InputRichBlockTable(cells=cells, is_bordered=True, is_striped=True, is_compact=True))
        if self.note:
            blocks.append(InputRichBlockFooter(text=self.note))
        return InputRichMessage(blocks=blocks, skip_entity_detection=True)

    def plain(self) -> str:
        # Fallback uses plain escaped HTML, never interpolated Rich HTML markup.
        pieces = [f"<b>{html.escape(self.title)}</b>", html.escape(self.subtitle)]
        for table in self.tables:
            if table.heading:
                pieces.append(f"<b>{html.escape(table.heading)}</b>")
            pieces.append(" · ".join(html.escape(clean(x)) for x in table.headers))
            pieces.extend(" · ".join(html.escape(clean(x)) for x in row) for row in table.rows[:30])
        if self.note:
            pieces.append(f"<i>{html.escape(self.note)}</i>")
        return "\n".join(p for p in pieces if p)


async def present(event: Message | CallbackQuery, screen: Screen, markup: InlineKeyboardMarkup) -> None:
    """Prefer Bot API Rich Messages. Only retry definitive API rejections."""
    message = event.message if isinstance(event, CallbackQuery) else None
    bot = event.bot
    chat_id = event.from_user.id if isinstance(event, CallbackQuery) else event.chat.id
    if message is not None:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message.message_id,
                                        rich_message=screen.rich(), reply_markup=markup)
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
        except TelegramNotFound:
            pass
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message.message_id,
                                        text=screen.plain(), parse_mode="HTML", reply_markup=legacy_markup(markup))
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            # Deleted/inaccessible/old message: send a replacement.
            if not any(x in str(exc).lower() for x in ("message to edit not found", "message can't be edited",
                                                      "message is not editable", "there is no text")):
                raise
    else:
        try:
            await bot.send_rich_message(chat_id=chat_id, rich_message=screen.rich(), reply_markup=markup)
            return
        except (TelegramBadRequest, TelegramNotFound):
            pass
    await bot.send_message(chat_id=chat_id, text=screen.plain(), parse_mode="HTML", reply_markup=legacy_markup(markup))


def status_name(value: Any) -> str:
    name = str(getattr(value, "name", value) or "")
    return {"PAID": "Оплачено", "PENDING": "В работе", "SENT": "Передано",
            "CONFIRMED": "Завершено", "CONFIRMED_AUTOMATICALLY": "Завершено",
            "ROLLED_BACK": "Возврат"}.get(name, "Неизвестно")


class Calculator(StatesGroup):
    input = State()


class CRMInput(StatesGroup):
    search = State()
    note = State()


COMMANDS = [
    BotCommand(command="start", description="Открыть панель продавца"),
    BotCommand(command="menu", description="Главное меню"),
    BotCommand(command="analytics", description="Оборот и прибыль"),
    BotCommand(command="calc", description="Калькулятор прибыли"),
    BotCommand(command="balance", description="Баланс и вывод"),
    BotCommand(command="profile", description="Сводка профиля"),
    BotCommand(command="orders", description="Последние сделки"),
    BotCommand(command="crm", description="CRM покупателей"),
    BotCommand(command="help", description="Как пользоваться"),
    BotCommand(command="cancel", description="Отменить текущий ввод"),
]


async def configure_bot_commands(bot: Any) -> None:
    await bot.set_my_commands(COMMANDS, scope=BotCommandScopeAllPrivateChats())


def parse_calculator(text: str) -> tuple[int, dict[str, int]]:
    parts = text.split()
    if len(parts) not in (3, 4, 5):
        raise ProfitError("Введите: цена закупка комиссия [авто/нет/сумма] [вывод].")
    price, purchase, category = parts[:3]
    premium = parts[3].lower() if len(parts) >= 4 else "авто"
    mode = "auto" if premium in {"авто", "auto"} else "none" if premium in {"нет", "none", "без"} else "manual"
    costs = read_costs({"salePrice": price, "purchasePrice": purchase, "categoryCommission": category,
                       "withdrawalCommission": parts[4] if len(parts) == 5 else "6",
                       "premiumMode": mode, "premiumPrice": premium if mode == "manual" else "0"}, scope="deal")
    return costs.sale, estimate(costs.sale, costs)


def create_dashboard_router(db: Any, gateway: Any, plugins: Any) -> Router:
    router = Router(name="seller-dashboard")
    analytics = ProfitAnalytics(db)
    crm = CustomerCRM(db)
    requests = asyncio.Semaphore(8)
    # Only successful read results are cached per owned account and short-lived.
    cache: dict[tuple[str, str], tuple[float, Any]] = {}
    ttl = 20

    async def active(uid: int) -> PlayerokAccount | None:
        async with db() as session:
            user = await session.get(TelegramUser, uid)
            if user is None or not user.active_account_id:
                return None
            return await session.scalar(select(PlayerokAccount).where(
                PlayerokAccount.id == user.active_account_id, PlayerokAccount.tg_user_id == uid,
            ))

    async def ensure(uid: int) -> None:
        async with db() as session:
            if await session.get(TelegramUser, uid) is None:
                session.add(TelegramUser(id=uid))
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()

    async def cached(account: PlayerokAccount, key: str, fetch: Any, *, force: bool = False) -> Any:
        cache_key = (str(account.id), key)
        prior = cache.get(cache_key)
        now = time.monotonic()
        if prior and now - prior[0] < (3 if force else ttl):
            return prior[1]
        async with requests:
            # Recheck after waiting on the global read limiter.
            prior = cache.get(cache_key)
            if prior and time.monotonic() - prior[0] < (3 if force else ttl):
                return prior[1]
            result = await fetch()
        cache[cache_key] = (time.monotonic(), result)
        if len(cache) > 250:
            cache.pop(next(iter(cache)))
        return result

    async def show_home(event: Message | CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        uid = event.from_user.id
        await ensure(uid)
        account = await active(uid)
        if account:
            enabled = await plugins.count_enabled(account.id)
            notifications = (account.settings or {}).get("notifications") or {}
            count = sum(bool(notifications.get(k, True)) for k in DEFAULT_SETTINGS["notifications"])
            screen = Screen("💎 Emerald Desk", "Панель продавца · @" + clean(account.username, 45), [
                Table(("Магазин", "Статус"), [("Аккаунт", "Подключён"), ("Плагины", enabled),
                                              ("Уведомления", f"{count}/{len(DEFAULT_SETTINGS['notifications'])}")]),
            ], "Данные магазина и все инструменты доступны прямо в Telegram.")
            markup = main_menu(private=True)
        else:
            screen = Screen("💎 Emerald Desk", "Добро пожаловать! Для работы подключите свой профиль Playerok.", [
                Table(("Шаг", "Действие"), [("01", "Подключить аккаунт"), ("02", "Открыть панель"), ("03", "Настроить уведомления")]),
            ], "Калькулятор доступен и без подключения аккаунта.")
            markup = keyboard([btn("Подключить аккаунт", "menu:accounts", "success")],
                              [btn("Калькулятор", "dash:calc"), btn("Помощь", "dash:help")])
        await present(event, screen, markup)

    @router.message(CommandStart(), F.text.regexp(r"^/start(?:@[A-Za-z0-9_]+)?\s*$"))
    @router.message(Command("menu"))
    async def home_msg(message: Message, state: FSMContext) -> None:
        await show_home(message, state)

    @router.callback_query(F.data.in_({"menu:main", "menu:root", "flow:cancel"}))
    async def home_cb(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await show_home(call, state)

    @router.callback_query(F.data == "dash:more")
    async def more(call: CallbackQuery) -> None:
        await call.answer()
        await present(call, Screen("⚙️ Инструменты", "Дополнительные разделы", [
            Table(("Раздел", "Назначение"), [("Аккаунты", "Выбор магазина"), ("Уведомления", "События"),
                    ("Плагины", "Настройки модулей"), ("Клиенты", "CRM покупателей"), ("Помощь", "Команды и справка")])
        ]), keyboard([btn("Аккаунты", "menu:accounts"), btn("Уведомления", "menu:notifications")],
                     [btn("Плагины", "menu:plugins"), btn("Помощь", "dash:help")],
                     [btn("CRM покупателей", "crm:home", "primary")],
                     [btn("Автовыдача", "menu:delivery"), btn("Автоответчик", "menu:autoreply")],
                     [btn("Автоподтверждение", "menu:autoconfirm"), btn("Управление ИИ", "menu:ai_manager")], back()))

    async def help_screen(event: Message | CallbackQuery) -> None:
        await present(event, Screen("📚 Быстрый старт", "Управление своим магазином", [
            Table(("Раздел", "Что делать"), [("Аккаунты", "Подключите собственный профиль"),
                   ("Чаты", "Читайте сообщения"), ("Сделки", "Смотрите статусы"),
                   ("Товары", "Управляйте лотами"), ("Аналитика", "Сверяйте оборот"),
                   ("Калькулятор", "Оценивайте расходы")]),
            Table(("Команда", "Раздел"), [(f"/{c.command}", c.description) for c in COMMANDS if c.command != "start"]),
        ], "Никому не отправляйте данные входа. Работайте в личном чате с ботом."), keyboard(
            [btn("Аккаунты", "menu:accounts", "primary"), btn("Калькулятор", "dash:calc")], back()))

    @router.message(Command("help"))
    async def help_msg(message: Message) -> None:
        await help_screen(message)

    @router.callback_query(F.data == "dash:help")
    async def help_cb(call: CallbackQuery) -> None:
        await call.answer()
        await help_screen(call)

    async def owned(event: Message | CallbackQuery) -> PlayerokAccount | None:
        account = await active(event.from_user.id)
        if account is None:
            await present(event, Screen("Подключите профиль", "Для этого раздела нужен собственный аккаунт Playerok.", []),
                          keyboard([btn("Аккаунты", "menu:accounts", "success")], back()))
        return account

    def error_screen(title: str, account: PlayerokAccount) -> Screen:
        return Screen(title, "@" + clean(account.username, 45), [],
                      "Playerok временно не ответил. Попробуйте обновить раздел позже.")

    async def profile_screen(event: Message | CallbackQuery, *, force: bool = False) -> None:
        account = await owned(event)
        if not account:
            return
        async def fetch() -> Any:
            client = await gateway.get_client(account)
            return await asyncio.gather(client.balance(), client.call("get_my_items", count=1),
                                        client.get_chats(type=ChatTypes.PM, count=1),
                                        client.get_deals(direction=ItemDealDirections.OUT, count=1),
                                        return_exceptions=True)
        try:
            bal, lots, chats, deals = await cached(account, "profile", fetch, force=force)
            balance = money(bal.get("available")) if isinstance(bal, dict) else "—"
            screen = Screen("👤 Профиль продавца", "@" + clean(account.username, 45), [
                Table(("Показатель", "Значение"), [("Доступный баланс", balance),
                     ("Товары", getattr(lots, "total_count", None)), ("Чаты", getattr(chats, "total_count", None)),
                     ("Продажи", getattr(deals, "total_count", None)), ("Плагины", await plugins.count_enabled(account.id))]),
            ], "— означает, что значение временно недоступно.")
        except Exception:
            screen = error_screen("Профиль", account)
        await present(event, screen, keyboard([btn("Обновить", "dash:profile:refresh", "primary")], back()))

    @router.message(Command("profile"))
    async def profile_msg(message: Message) -> None:
        await profile_screen(message)

    @router.callback_query(F.data.in_({"menu:profile", "dash:profile:refresh"}))
    async def profile_cb(call: CallbackQuery) -> None:
        await call.answer("Загружаю…")
        await profile_screen(call, force=call.data.endswith("refresh"))

    async def balance_screen(event: Message | CallbackQuery, *, force: bool = False) -> None:
        account = await owned(event)
        if not account:
            return
        async def fetch() -> Any:
            return await (await gateway.get_client(account)).balance()
        try:
            bal = await cached(account, "balance", fetch, force=force)
            screen = Screen("💰 Баланс", "@" + clean(account.username, 45), [
                Table(("Средства", "Сумма"), [(label, money(bal.get(key))) for label, key in (
                      ("Доступно", "available"), ("К выводу", "withdrawable"), ("Ожидаемый доход", "pendingIncome"),
                      ("Заморожено", "frozen"), ("Всего", "value"))]),
            ], "Ожидаемый доход и замороженные средства не равны доступному балансу.")
        except Exception:
            screen = error_screen("Баланс", account)
        await present(event, screen, keyboard([btn("Вывод / история", "balance:withdrawals", "success")],
                                              [btn("Обновить", "dash:balance:refresh", "primary")], back()))

    @router.message(Command("balance"))
    async def balance_msg(message: Message, state: FSMContext) -> None:
        await state.clear()
        await balance_screen(message)

    @router.callback_query(F.data.in_({"menu:balance", "dash:balance:refresh"}))
    async def balance_cb(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer("Загружаю…")
        await balance_screen(call, force=call.data.endswith("refresh"))

    async def orders_screen(event: Message | CallbackQuery, page_number: int = 0, *, force: bool = False) -> None:
        account = await owned(event)
        if not account:
            return
        async def fetch() -> Any:
            client = await gateway.get_client(account)
            page = await client.get_deals(direction=ItemDealDirections.OUT, count=24)
            return [d for d in (getattr(page, "deals", None) or []) if d]
        try:
            deals = await cached(account, "orders", fetch, force=force)
            size = 6
            pages = max(1, (len(deals) + size - 1) // size)
            page_number = min(max(0, page_number), pages - 1)
            rows = deals[page_number*size:(page_number+1)*size]
            screen = Screen("📦 Последние сделки", f"@{clean(account.username, 45)} · {page_number+1}/{pages}", [
                Table(("Товар", "₽", "Статус"), [(f"{page_number*size+i+1}. {clean(getattr(getattr(d,'item',None),'name',None), 24)}",
                         money(getattr(getattr(d,"item",None),"price",None)), status_name(getattr(d,"status",None))) for i,d in enumerate(rows)])
            ], "Первые 24 сделки. Выберите строку с номером, чтобы открыть подробности.")
            buttons = [[btn(f"{page_number*size+i+1}. {clean(getattr(getattr(d,'item',None),'name',None), 26)}",
                            f"deal:view:{d.id}")] for i, d in enumerate(rows) if len(f"deal:view:{d.id}".encode()) <= 64]
            nav = []
            if page_number > 0:
                nav.append(btn("‹", f"dash:orders:{page_number-1}"))
            nav.append(InlineKeyboardButton(text=f"{page_number+1}/{pages}", disabled=DisabledButton()))
            if page_number+1 < pages:
                nav.append(btn("›", f"dash:orders:{page_number+1}"))
            if nav: buttons.append(nav)
        except Exception:
            screen, buttons = error_screen("Сделки", account), []
        await present(event, screen, keyboard(*buttons, [btn("Обновить", "dash:orders:refresh", "primary")], back()))

    @router.message(Command("orders"))
    async def orders_msg(message: Message) -> None:
        await orders_screen(message)

    @router.callback_query(F.data == "menu:deals")
    @router.callback_query(F.data.startswith("dash:orders:"))
    async def orders_cb(call: CallbackQuery) -> None:
        key = call.data.rsplit(":",1)[-1]
        await call.answer("Загружаю…")
        await orders_screen(call, int(key) if key.isdigit() and len(key)<3 else 0, force=key=="refresh")

    async def analytics_screen(event: Message | CallbackQuery, days: int = 7, tz: str = "msk", view: str = "summary") -> None:
        account = await owned(event)
        if not account:
            return
        zone = "Europe/Moscow" if tz == "msk" else "UTC"
        try:
            async with requests:
                client = await gateway.get_client(account)
                report = await analytics.summary(account.id, client, days, zone, account.playerok_user_id)
            if view == "daily":
                daily = report["daily"]
                tables = [Table(("Дата", "Сделок", "Оборот"),
                                [(r["date"][5:],r["count"],money(r["turnover"])) for r in daily])]
            else:
                tables = [Table(("Показатель", "Значение"), [("Оборот", money(report["turnover"])),
                           ("Прибыль · оценка",money(report["profit"])),("С расходами",f"{report['covered']}/{report['completed']}"),
                           ("Завершено",report["completed"]),("В работе",report["open"]),("Возвраты",report["returned"])])]
                if report.get("top"):
                    tables.append(Table(("Товар","Продаж","Оборот"),[(clean(r["name"],28),r["count"],money(r["turnover"])) for r in report["top"][:5]],"Топ лотов"))
            note = "Прибыль учитывает только сделки с заполненными расходами. "
            if report.get("partial"): note += "Выборка ограничена. "
            if report.get("missingPrice"): note += f"Сделок без цены: {report['missingPrice']}. "
            screen = Screen("📊 Аналитика", f"@{clean(account.username,40)} · {report['start']} — {report['end']} · {'МСК' if tz=='msk' else 'UTC'}",tables,note)
        except Exception:
            screen = error_screen("Аналитика", account)
        opts = [btn(label,f"dash:analytics:{d}:{tz}:{view}", "primary" if d==days else None) for d,label in ((1,"Сегодня"),(7,"7 дней"),(30,"30 дней"))]
        await present(event, screen, keyboard(opts,
              [btn("По дням" if view=="summary" else "Сводка", f"dash:analytics:{days}:{tz}:{'daily' if view=='summary' else 'summary'}"),
               btn("МСК" if tz=="utc" else "UTC",f"dash:analytics:{days}:{'msk' if tz=='utc' else 'utc'}:{view}")],
              [btn("Калькулятор", "dash:calc", "success")],back()))

    @router.message(Command("analytics"))
    async def analytics_msg(message: Message) -> None:
        await analytics_screen(message)

    @router.callback_query(F.data.startswith("dash:analytics:"))
    async def analytics_cb(call: CallbackQuery) -> None:
        parts = call.data.split(":")
        if len(parts)!=5 or parts[2] not in {"1","7","30"} or parts[3] not in {"msk","utc"} or parts[4] not in {"daily","summary"}:
            await call.answer("Выберите допустимый период."); return
        await call.answer("Собираю отчёт…")
        await analytics_screen(call,int(parts[2]),parts[3],parts[4])

    @router.callback_query(F.data.in_({"menu:plugins", "plugins:mine"}))
    @router.callback_query(F.data.startswith("dash:plugins:"))
    async def plugins_cb(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        account = await owned(call)
        if not account:
            return
        modules = plugins.ordered()
        page_size = 6
        pages = max(1, (len(modules) + page_size - 1) // page_size)
        suffix = call.data.rsplit(":",1)[-1]
        page = min(int(suffix),pages-1) if suffix.isdigit() and len(suffix)<4 else 0
        rows, buttons = [], []
        for index, plugin in enumerate(modules[page*page_size:(page+1)*page_size], start=page*page_size):
            enabled, _ = await plugins.resolved_state(account.id,plugin)
            rows.append((clean(plugin.name,38), "Включён" if enabled else "Выключен"))
            buttons.append([btn(f"{'✓' if enabled else '○'} {clean(plugin.name,36)}", f"plugin:view:{index}",
                                "success" if enabled else None)])
        nav = []
        if page > 0: nav.append(btn("‹",f"dash:plugins:{page-1}"))
        nav.append(InlineKeyboardButton(text=f"{page+1}/{pages}", disabled=DisabledButton()))
        if page+1 < pages: nav.append(btn("›",f"dash:plugins:{page+1}"))
        buttons.append(nav)
        if call.from_user.id in operator_ids():
            buttons.append([btn("Управление установкой", "plugins:tools_hub", "primary"),
                            btn("Каталог", "plugins:catalog:0")])
        await present(call, Screen("🧩 Плагины", "@" + clean(account.username,45),
                 [Table(("Плагин", "Статус"), rows)], "Выберите установленный плагин, чтобы открыть его существующие настройки."),
                 keyboard(*buttons,back()))

    notification_labels = {"new_message": "Сообщения", "new_deal": "Новые заказы",
                           "deal_status": "Статусы сделок", "new_review": "Отзывы", "errors": "Ошибки API"}

    async def notifications_screen(event: CallbackQuery, account: PlayerokAccount) -> None:
        config = (account.settings or {}).get("notifications") or {}
        rows = [(label, "Включены" if config.get(key, True) else "Выключены")
                for key, label in notification_labels.items()]
        keys = [[btn(("✓ " if config.get(key, True) else "○ ") + label, f"notify:{key}",
                     "success" if config.get(key, True) else None)] for key,label in notification_labels.items()]
        await present(event, Screen("🔔 Уведомления", "@" + clean(account.username, 45),
                [Table(("Событие", "Статус"), rows)], "Изменения относятся только к выбранному аккаунту."),
                keyboard(*keys, back()))

    @router.callback_query(F.data == "menu:notifications")
    async def notifications_cb(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        account = await owned(call)
        if account:
            await notifications_screen(call, account)

    @router.callback_query(F.data.startswith("notify:"))
    async def notification_toggle(call: CallbackQuery) -> None:
        key = call.data.split(":",1)[1]
        if key not in notification_labels:
            await call.answer("Неизвестная настройка.")
            return
        account = await active(call.from_user.id)
        if not account:
            await call.answer("Сначала подключите аккаунт.", show_alert=True)
            return
        async with db() as session:
            record = await session.scalar(select(PlayerokAccount).where(
                 PlayerokAccount.id == account.id, PlayerokAccount.tg_user_id == call.from_user.id).with_for_update())
            if record is None:
                await call.answer("Аккаунт не найден.", show_alert=True)
                return
            raw = dict(record.settings or {})
            cfg = dict(raw.get("notifications") or {})
            cfg[key] = not bool(cfg.get(key, True))
            record.settings = {**raw, "notifications": cfg}
            await session.commit()
            account.settings = record.settings
        await call.answer("Сохранено")
        await notifications_screen(call, account)

    async def crm_context(state: FSMContext, account: PlayerokAccount) -> dict[str, Any]:
        data = (await state.get_data()).get("crm", {})
        if data.get("account") != str(account.id):
            data = {"account": str(account.id), "q": "", "filter": "all", "sort": "recent"}
            await state.update_data(crm=data)
        return data

    async def crm_list_screen(event: Message | CallbackQuery, state: FSMContext, page: int = 0) -> None:
        account = await owned(event)
        if not account:
            return
        ctx = await crm_context(state, account)
        try:
            await crm.ensure_loaded(account, gateway)
            data = await crm.list(account.id, q=ctx["q"], sort=ctx["sort"], filter_=ctx["filter"], page=page)
        except Exception:
            await present(event, error_screen("CRM покупателей", account), keyboard([btn("Повторить","crm:home","primary")],back()))
            return
        summary = data["summary"]
        subtitle = f"@{clean(account.username,40)} · {summary['buyers']} клиентов · {summary['repeat']} повторных"
        if ctx["q"]:
            subtitle += f" · Поиск: {clean(ctx['q'],30)}"
        title = Screen("👥 CRM покупателей", subtitle, [
            Table(("Клиент","Сделок","Оборот"), [
                (("★ " if c["vip"] else "") + clean(c["username"],23), c["orders"], money(c["turnover"]))
                for c in data["items"]]),
        ], ("Сохранённая история; обновление до 240 последних сделок. Оборот по цене лота. " +
            ("Выборка ограничена последними 240 сделками при каждом обновлении. " if data["partial"] else "") +
            (data["syncError"] or ("Обновлено: " + data["lastSync"][:16].replace("T"," ") + " UTC" if data["lastSync"] else "Нет данных."))))
        keys = [[btn(("★ " if c["vip"] else "")+clean(c["username"],30), f"crm:customer:{c['id']}:0")] for c in data["items"]]
        nav = []
        if data["page"] > 0: nav.append(btn("‹", f"crm:list:{data['page']-1}"))
        nav.append(InlineKeyboardButton(text=f"{data['page']+1}/{data['pages']}", disabled=DisabledButton()))
        if data["page"]+1<data["pages"]: nav.append(btn("›",f"crm:list:{data['page']+1}"))
        filters = [btn(label, f"crm:filter:{key}", "primary" if ctx["filter"] == key else None)
                   for key,label in (("all","Все"),("repeat","Повторные"),("active","В работе"),("vip","VIP"))]
        sorts = [btn(label, f"crm:sort:{key}", "primary" if ctx["sort"]==key else None)
                 for key,label in (("recent","Последние"),("turnover","Оборот"),("orders","Заказы"))]
        await present(event,title,keyboard(filters[:2],filters[2:],sorts,*keys,nav,
                [btn("Поиск","crm:search"),btn("Обновить","crm:sync","success")],
                *([[btn("Сбросить поиск","crm:reset")]] if ctx["q"] else []),back()))

    @router.message(Command("crm"))
    async def crm_command(message: Message, state: FSMContext) -> None:
        await state.clear()
        await crm_list_screen(message,state)

    @router.callback_query(F.data == "crm:home")
    async def crm_home(call: CallbackQuery,state: FSMContext) -> None:
        await state.clear()
        await call.answer("Загружаю CRM…")
        await crm_list_screen(call,state)

    @router.callback_query(F.data.startswith("crm:list:"))
    async def crm_page(call: CallbackQuery,state: FSMContext) -> None:
        page = call.data.rsplit(":",1)[-1]
        await state.set_state(None)
        await call.answer()
        await crm_list_screen(call,state,int(page) if page.isdigit() and len(page)<6 else 0)

    @router.callback_query(F.data.startswith("crm:filter:") | F.data.startswith("crm:sort:") | (F.data=="crm:reset"))
    async def crm_filter(call: CallbackQuery,state: FSMContext) -> None:
        await state.set_state(None)
        await call.answer()
        account=await owned(call)
        if not account:return
        ctx=await crm_context(state,account)
        parts=call.data.split(":")
        if parts[1]=="reset": ctx["q"]=""
        elif len(parts)==3 and parts[1]=="filter" and parts[2] in {"all","repeat","active","vip"}:ctx["filter"]=parts[2]
        elif len(parts)==3 and parts[1]=="sort" and parts[2] in {"recent","turnover","orders"}:ctx["sort"]=parts[2]
        await state.update_data(crm=ctx)
        await crm_list_screen(call,state)

    @router.callback_query(F.data == "crm:sync")
    async def crm_sync(call: CallbackQuery,state: FSMContext) -> None:
        await state.set_state(None)
        await call.answer("Обновляю сделки…")
        account=await owned(call)
        if not account:return
        await crm.sync(account,gateway)
        await crm_list_screen(call,state)

    @router.callback_query(F.data == "crm:search")
    async def crm_search(call: CallbackQuery,state: FSMContext) -> None:
        await call.answer()
        account=await owned(call)
        if not account:return
        await crm_context(state,account)
        await state.set_state(CRMInput.search)
        await present(call,Screen("Поиск покупателя","Введите часть имени покупателя.",[], "До 120 символов"),
                      keyboard([btn("Отмена","crm:list:0")],back()))

    @router.message(CRMInput.search,F.text,~F.text.startswith("/"))
    async def crm_search_input(message: Message,state: FSMContext) -> None:
        account=await owned(message)
        if not account:return
        if len(message.text)>120:
            await message.answer("Имя не длиннее 120 символов.");return
        ctx=await crm_context(state,account)
        ctx["q"]=message.text.strip()
        await state.update_data(crm=ctx)
        await state.set_state(None)
        await crm_list_screen(message,state)

    async def crm_customer_screen(event: Message | CallbackQuery, account: PlayerokAccount, buyer_id: int, page: int=0) -> None:
        try: c=await crm.detail(account.id,buyer_id,page)
        except LookupError:
            await present(event,Screen("Покупатель не найден","Проверьте выбранный аккаунт.",[]),keyboard([btn("К клиентам","crm:list:0")],back()))
            return
        note=c["note"] or "Нет заметки"
        tables=[Table(("Показатель","Значение"),[("Всего сделок",c["orders"]),("Завершено",c["completed"]),
                  ("В работе",c["active"]),("Возвраты",c["refunded"]),("Оборот",money(c["turnover"])),
                  ("Последняя сделка",(c["lastDeal"] or "—")[:10])]),
                Table(("Товар","Цена","Статус"),[(clean(d["title"],25),money(d["amount"]),status_name(d["status"])) for d in c["history"]],"История"),
                Table(("Заметка продавца",),[(note[i:i+90],) for i in range(0,len(note),90)])]
        keys=[[btn("Заметка","crm:note:"+str(buyer_id)),btn("Убрать VIP" if c["vip"] else "Отметить VIP",f"crm:vip:{buyer_id}","success" if c["vip"] else None)]]
        nav=[]
        if c["page"]>0:nav.append(btn("‹",f"crm:customer:{buyer_id}:{c['page']-1}"))
        nav.append(InlineKeyboardButton(text=f"{c['page']+1}/{c['pages']}",disabled=DisabledButton()))
        if c["page"]+1<c["pages"]:nav.append(btn("›",f"crm:customer:{buyer_id}:{c['page']+1}"))
        keys.append(nav)
        if c["chatId"] and len(f"chat:open:{c['chatId']}".encode())<=64:keys.append([btn("Открыть чат",f"chat:open:{c['chatId']}")])
        await present(event,Screen(("★ " if c["vip"] else "👤 ")+clean(c["username"],50),
            "Повторный покупатель" if c["completed"]>=2 else "Карточка покупателя",tables,
            f"Оборот подтверждённых сделок. Без известной цены: {c['unpriced']}."),keyboard(*keys,[btn("‹ К клиентам","crm:list:0")],back()))

    @router.callback_query(F.data.startswith("crm:customer:"))
    async def crm_customer(call: CallbackQuery,state: FSMContext) -> None:
        parts=call.data.split(":")
        if len(parts)!=4 or not all(x.isdigit() and len(x)<=10 for x in parts[2:]):
            await call.answer("Некорректная карточка.");return
        await state.set_state(None)
        await call.answer()
        account=await owned(call)
        if account:await crm_customer_screen(call,account,int(parts[2]),min(100000,int(parts[3])))

    @router.callback_query(F.data.startswith("crm:vip:") | F.data.startswith("crm:note:"))
    async def crm_action(call:CallbackQuery,state:FSMContext) -> None:
        parts=call.data.split(":")
        if len(parts)!=3 or not parts[2].isdigit() or len(parts[2])>10:
            await call.answer("Некорректная карточка.");return
        await call.answer()
        account=await owned(call)
        if not account:return
        buyer_id=int(parts[2])
        try:c=await crm.detail(account.id,buyer_id)
        except LookupError:
            await crm_customer_screen(call,account,buyer_id);return
        if parts[1]=="vip":
            await crm.update(account.id,buyer_id,{"vip":not c["vip"]})
            await crm_customer_screen(call,account,buyer_id);return
        await state.update_data(crm_target={"account":str(account.id),"buyer":buyer_id})
        await state.set_state(CRMInput.note)
        await present(call,Screen("Заметка о покупателе",clean(c["username"]),[],
            "Введите заметку до 1000 символов. Отправьте «-» для удаления. Не записывайте пароли, коды и платёжные данные."),
            keyboard([btn("Отмена",f"crm:customer:{buyer_id}:0")],back()))

    @router.message(CRMInput.note,F.text,~F.text.startswith("/"))
    async def crm_note_input(message: Message,state:FSMContext) -> None:
        account=await owned(message)
        if not account:return
        target=(await state.get_data()).get("crm_target",{})
        if target.get("account")!=str(account.id):
            await state.clear();await message.answer("Аккаунт изменился. Откройте /crm заново.");return
        try:
            await crm.update(account.id,target["buyer"],{"note":"" if message.text.strip()=="-" else message.text})
        except (CrmError,LookupError) as exc:
            await message.answer(str(exc));return
        await state.set_state(None)
        await crm_customer_screen(message,account,target["buyer"])

    async def calc_prompt(event: Message | CallbackQuery, state: FSMContext) -> None:
        await state.set_state(Calculator.input)
        await present(event, Screen("🧮 Калькулятор прибыли", "Введите цифры через пробел: цена, закупка, комиссия категории (%).", [
            Table(("Пример", "Значение"), [("Цена", "500 ₽"), ("Закупка", "150 ₽"), ("Комиссия", "20%"), ("Премиум", "25 ₽ / 500 ₽"), ("Вывод", "6%")]),
        ], "Пример: 500 150 20 · Можно указать 4-й параметр: авто, нет или стоимость премиума; 5-й — комиссия вывода."),
                      keyboard([btn("Рассчитать пример", "dash:calc:example", "primary")],back()))

    async def calc_result(event: Message | CallbackQuery, text: str, state: FSMContext) -> None:
        try:
            _, result = parse_calculator(text)
        except ProfitError as exc:
            if isinstance(event, Message):
                await event.answer(str(exc) + "\nПример: 500 150 20")
            return
        await state.clear()
        screen = Screen("🧮 Расчёт прибыли", "Оценка по вашим параметрам • без списаний", [
            Table(("Показатель","Сумма"), [(label,money(format_units(result[key]))) for label,key in (
                ("Цена","sale"),("Закупка","purchase"),("Комиссия категории","categoryFee"),
                ("Премиум","premiumFee"),("Комиссия вывода","withdrawalFee"),("К получению","withdrawalAmount"),("Прибыль","profit"))]),
            ], "Фактические тарифы, возвраты и налоги могут отличаться.")
        copied = f"Цена: {money(format_units(result['sale']))} · К получению: {money(format_units(result['withdrawalAmount']))} · Расчётная прибыль: {money(format_units(result['profit']))}"
        await present(event,screen,keyboard(
            [InlineKeyboardButton(text="Скопировать расчёт", copy_text=CopyTextButton(text=copied))],
            [btn("Новый расчёт","dash:calc","primary")],back()))

    @router.message(Command("calc"))
    async def calc_msg(message: Message,state: FSMContext,command: CommandObject) -> None:
        if command.args:
            await calc_result(message,command.args,state)
        else:
            await calc_prompt(message,state)

    @router.callback_query(F.data == "dash:calc")
    async def calc_cb(call: CallbackQuery,state: FSMContext) -> None:
        await call.answer()
        await calc_prompt(call,state)

    @router.callback_query(F.data == "dash:calc:example")
    async def calc_example(call: CallbackQuery,state: FSMContext) -> None:
        await call.answer()
        await calc_result(call,"500 150 20",state)

    @router.message(Calculator.input, F.text, ~F.text.startswith("/"))
    async def calc_input(message: Message,state: FSMContext) -> None:
        await calc_result(message,message.text,state)

    return router
