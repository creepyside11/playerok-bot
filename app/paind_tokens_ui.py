"""Private seller panel for Paind Tokens lot bindings."""
from __future__ import annotations

import html
import re
import secrets
from urllib.parse import urlencode

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from playerokapi.enums import ItemStatuses

from .config import mini_app_url
from .handlers import active_account, clip, edit, require_account, svc
from .paind_tokens import PACK_LIMIT, PaindReceipt, PaindRule, ident, now
from .plugin_system import PluginState

router = Router(name="paind_tokens_ui")
PAGE = 6
# Exclude sold, expired, blocked and declined copies even if the API ignores its filter.
BINDABLE = {
    ItemStatuses.APPROVED: "Активен",
    ItemStatuses.DRAFT: "Черновик",
    ItemStatuses.PENDING_APPROVAL: "На проверке",
    ItemStatuses.PENDING_MODERATION: "На модерации",
}


def lot_choice(lot, account):
    item_id = ident(getattr(lot, "id", None))
    owner = getattr(getattr(lot, "user", None), "id", None)
    status = getattr(lot, "status", None)
    if not item_id or status not in BINDABLE or (owner and owner != account.playerok_user_id):
        return None
    price = getattr(lot, "price", None)
    display_price = (f"{price:.2f}".rstrip("0").rstrip(".") + " ₽"
                     if type(price) in (int, float) and 0 <= price < 10**12 else "")
    return (item_id, str(getattr(lot, "name", "") or "Лот")[:256], BINDABLE[status], display_price)


def listing_brief(lot, title, status="", price=""):
    extra = " · ".join(html.escape(x) for x in (status, price) if x)
    return (f"📦 <b>{html.escape(title)}</b>\nID Playerok: <code>{html.escape(lot)}</code>"
            + (f"\n{extra}" if extra else ""))


def button_label(row):
    lot, title, status, price = row
    return " · ".join(x for x in (clip(title, 23), status, price, "#" + lot[-8:]) if x)


class PaindBind(StatesGroup):
    amount = State()


def bk(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def markup(*rows):
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def fmt(n):
    return f"{n:,}".replace(",", " ")


def field(data, key):
    value = data.get(key)
    return value if isinstance(value, str) else ""


def allowed(call, account):
    return (
        account is not None
        and account.tg_user_id == call.from_user.id
        and call.message is not None
        and call.message.chat.type == ChatType.PRIVATE
    )


async def seller(call):
    if call.message is None or call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Откройте настройки в личном чате с ботом.", show_alert=True)
        return None
    acc = await require_account(call)
    if acc is not None and not allowed(call, acc):
        await call.answer("Нет доступа к этому аккаунту.", show_alert=True)
        return None
    return acc


async def seller_lots(account):
    client = await svc().gateway.get_client(account)
    rows = {}
    cursor = None
    for _ in range(4):
        res = await client.call("get_my_items", statuses=list(BINDABLE), count=24, after_cursor=cursor)
        for lot in list(getattr(res, "items", None) or []):
            choice = lot_choice(lot, account)
            if choice:
                rows.setdefault(choice[0], choice)
        info = getattr(res, "page_info", None)
        nxt = getattr(info, "end_cursor", None)
        if not getattr(info, "has_next_page", False) or not nxt or nxt == cursor:
            break
        cursor = nxt
    return sorted(rows.values(), key=lambda row: row[2] != BINDABLE[ItemStatuses.APPROVED])


async def show_rules(call, account, state, page=0, already_answered=False):
    async with svc().db() as db:
        records = (
            await db.scalars(
                select(PaindRule).where(PaindRule.account_id == account.id)
                .order_by(PaindRule.lot_title, PaindRule.lot_id)
            )
        ).all()
        enabled = await db.scalar(
            select(PluginState.enabled).where(
                PluginState.account_id == account.id,
                PluginState.plugin_id == "paind_tokens",
            )
        )
    nonce = secrets.token_hex(5)
    page = max(0, min(page, (len(records)-1)//PAGE))
    part = records[page*PAGE:(page+1)*PAGE]
    await state.clear()
    await state.update_data(paind_account=str(account.id), paind_nonce=nonce, paind_rules=[r.lot_id for r in part])
    rows = [[bk("＋ Привязать лот Playerok", "pdt:pick")]]
    for i, record in enumerate(part):
        dot = "●" if record.enabled else "○"
        rows.append([bk(f"{dot} {clip(record.lot_title, 20)} · #{record.lot_id[-8:]} · {fmt(record.tokens)}", f"pdt:rule:{nonce}:{i}")])
    nav = []
    if page > 0:
        nav.append(bk("‹ Назад", f"pdt:list:{page-1}"))
    if (page+1)*PAGE < len(records):
        nav.append(bk("Далее ›", f"pdt:list:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([bk("Настройка подключения", "pdt:info"), bk("Проверить сделки", "pdt:checks")])
    rows.append([bk("‹ Мои плагины", "plugins:mine")])
    status = "включён" if enabled else "выключен: включите его в меню «Мои плагины»"
    note = "Кол-во токенов указано за одну оплаченную сделку." if records else "Нет привязанных лотов. Выберите лот и задайте пакет токенов."
    if not already_answered:
        await call.answer()
    await edit(call, f"✦ <b>Paind Tokens · Автовыдача</b>\n\nПлагин {status}.\n\n{note}", markup(*rows))


@router.callback_query((F.data == "pdt:open") | F.data.regexp(r"^pdt:list:[0-9]{1,5}$"))
async def open_panel(call: CallbackQuery, state: FSMContext):
    account = await seller(call)
    if account is not None:
        await show_rules(call, account, state, 0 if call.data == "pdt:open" else int(call.data.rsplit(":", 1)[-1]))


async def show_picker(call, state, data, page, already_answered=False):
    lots = data.get("paind_lots") or []
    page = max(0, min(page, (len(lots)-1)//PAGE))
    nonce = field(data, "paind_nonce")
    if any(not isinstance(row, (tuple, list)) or len(row) != 4 for row in lots):
        await state.clear()
        if not already_answered:
            await call.answer()
        await edit(call, "Список изменился. Откройте лоты заново.", markup([bk("Обновить лоты", "pdt:pick")]))
        return
    rows = [
        [bk(button_label(row), f"pdt:lot:{nonce}:{i}")]
        for i, row in enumerate(lots[page*PAGE:(page+1)*PAGE], page*PAGE)
    ]
    nav = []
    if page:
        nav.append(bk("‹ Назад", f"pdt:page:{nonce}:{page-1}"))
    if (page+1)*PAGE < len(lots):
        nav.append(bk("Далее ›", f"pdt:page:{nonce}:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([bk("‹ Привязанные лоты", "pdt:open")])
    if not already_answered:
        await call.answer()
    lead = (f"Аккаунт: <b>{html.escape(field(data, 'paind_seller_name'))}</b>. Выбирайте по цене и ID, а не только по названию. "
            "Проданные и архивные лоты скрыты." if lots else "Активных лотов, лотов на модерации или черновиков не найдено.")
    await edit(call, f"🔗 <b>Привязать лот Playerok</b>\n\n{lead}", markup(*rows))


@router.callback_query(F.data == "pdt:pick")
async def pick_lot(call: CallbackQuery, state: FSMContext):
    account = await seller(call)
    if account is None:
        return
    await state.clear()
    await call.answer("Загружаю лоты Playerok…")
    try:
        lots = await seller_lots(account)
    except Exception:
        await edit(call, "Не получилось загрузить лоты. Привязки не изменились.", markup([bk("‹ Назад", "pdt:open")]))
        return
    data = {"paind_account": str(account.id), "paind_nonce": secrets.token_hex(5), "paind_lots": lots, "paind_seller_name": str(account.username or "")}
    await state.update_data(**data)
    await show_picker(call, state, data, 0, already_answered=True)


async def cached(call, state, account):
    data = await state.get_data()
    parts = call.data.split(":")
    if len(parts) != 4 or parts[2] != field(data, "paind_nonce") or str(account.id) != field(data, "paind_account"):
        await call.answer("Меню устарело или выбран другой аккаунт. Откройте Paind Tokens заново.", show_alert=True)
        return None, None
    return data, int(parts[3])


@router.callback_query(F.data.regexp(r"^pdt:page:[a-f0-9]{10}:[0-9]{1,5}$"))
async def page_lots(call: CallbackQuery, state: FSMContext):
    account = await seller(call)
    if account is not None:
        data, page = await cached(call, state, account)
        if data is not None:
            await show_picker(call, state, data, page)


async def ask_amount(call, state, lot, title, status="", price="", *, mode="edit"):
    await state.set_state(PaindBind.amount)
    await state.update_data(paind_selected_lot=lot, paind_selected_title=title,
                            paind_mode=mode, paind_status=status, paind_price=price)
    instruction = ("Привязка будет включена только для этого ID и только для будущих покупок. "
                   if mode == "bind" else "Статус привязки не изменится. ")
    await call.answer()
    await edit(
        call,
        listing_brief(lot, title, status, price) + "\n\n" + instruction +
        "Сколько токенов выдавать за сделку? Пришлите целое число, например <code>60000000</code>.",
        markup([bk("‹ Отмена", "pdt:open")]),
    )


@router.callback_query(F.data.regexp(r"^pdt:lot:[a-f0-9]{10}:[0-9]{1,5}$"))
async def select_lot(call: CallbackQuery, state: FSMContext):
    account = await seller(call)
    if account is None:
        return
    data, i = await cached(call, state, account)
    if data is not None:
        lots = data.get("paind_lots") or []
        if i >= len(lots):
            await call.answer("Список устарел.", show_alert=True)
            return
        row = lots[i]
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            await call.answer("Меню обновилось. Откройте список заново.", show_alert=True)
            return
        await ask_amount(call, state, *row, mode="bind")


@router.callback_query(F.data.regexp(r"^pdt:(rule|amount|enable|disable|sent):[a-f0-9]{10}:[0-9]{1,5}$"))
async def rule_menu(call: CallbackQuery, state: FSMContext):
    account = await seller(call)
    if account is None:
        return
    data, i = await cached(call, state, account)
    if data is None:
        return
    ids = data.get("paind_rules") or []
    if i >= len(ids):
        await call.answer("Список устарел.", show_alert=True)
        return
    action, nonce = call.data.split(":")[1:3]
    async with svc().db() as db:
        rule = await db.get(PaindRule, (account.id, ids[i]))
        if rule is None:
            await call.answer("Привязка не найдена.", show_alert=True)
            return
        if action == "amount":
            await ask_amount(call, state, rule.lot_id, rule.lot_title)
            return
        if action in ("enable", "disable", "sent"):
            if action == "sent":
                rule.auto_sent = not rule.auto_sent
            elif action == "enable" and not rule.enabled:
                rule.enabled = True
                rule.bound_at = now()
            elif action == "disable":
                rule.enabled = False
            await db.commit()
        rule_title, tokens, enabled, sent = rule.lot_title, rule.tokens, rule.enabled, rule.auto_sent
    flag = "Включена" if enabled else "На паузе"
    auto = "да" if sent else "нет"
    await call.answer()
    await edit(call,
        listing_brief(ids[i], rule_title) + f"\n\nПакет: <b>{fmt(tokens)} токенов</b>\nПривязка: <b>{flag}</b>\nОтмечать выполненным после выдачи: <b>{auto}</b>",
        markup([bk("Изменить пакет", f"pdt:amount:{nonce}:{i}")],
               [bk("Поставить на паузу" if enabled else "Включить привязку", f"pdt:{'disable' if enabled else 'enable'}:{nonce}:{i}")],
               [bk("Переключить авто-завершение", f"pdt:sent:{nonce}:{i}")],
               [bk("‹ Привязанные лоты", "pdt:open")]))


@router.message(PaindBind.amount, F.chat.type == ChatType.PRIVATE, F.text)
async def set_amount(message: Message, state: FSMContext):
    acc = await active_account(message.from_user.id)
    data = await state.get_data()
    lot = ident(field(data, "paind_selected_lot"))
    title = field(data, "paind_selected_title")
    if not acc or acc.tg_user_id != message.from_user.id or str(acc.id) != field(data, "paind_account") or not lot or not title:
        await state.clear()
        await message.answer("Выбранный аккаунт изменился. Откройте привязку заново.")
        return
    mode = field(data, "paind_mode")
    if mode not in ("bind", "edit"):
        await state.clear()
        await message.answer("Меню обновилось. Выберите лот заново.")
        return
    raw = re.sub(r"[ \u00a0\u202f]", "", message.text.strip())
    if not re.fullmatch(r"[0-9]{1,16}", raw) or not 1 <= int(raw) <= PACK_LIMIT:
        await message.answer("Введите целое число от 1 до 1 000 000 000 000 без сокращений, например 60 000 000.")
        return
    tokens = int(raw)
    if mode == "bind":
        # Re-read by exact ID. A cached picker can become stale while the seller enters the amount.
        try:
            client = await svc().gateway.get_client(acc)
            found = await client.get_item(lot)
            selected = lot_choice(found, acc)
            if selected and not getattr(getattr(found, "user", None), "id", None):
                # Some short responses lack the owner: verify from the current account's own inventory.
                selected = next((row for row in await seller_lots(acc) if row[0] == lot), None)
        except Exception:
            await message.answer("Не удалось проверить лот на Playerok. Привязка не менялась. Повторите ввод позже.")
            return
        expected = (lot, title, field(data, "paind_status"), field(data, "paind_price"))
        if selected != expected:
            await state.clear()
            await message.answer("Лот изменился, продан или не принадлежит этому аккаунту. "
                                 "Привязка не менялась. Выберите актуальный ID.",
                                 reply_markup=markup([bk("Выбрать лот", "pdt:pick")]))
            return
    async with svc().db() as db:
        rule = await db.get(PaindRule, (acc.id, lot), with_for_update=True)
        if rule is None:
            if mode != "bind":
                await state.clear()
                await message.answer("Привязка не найдена. Выберите лот заново.")
                return
            rule = PaindRule(account_id=acc.id, lot_id=lot, lot_title=title, enabled=True,
                             auto_sent=True, tokens=tokens, bound_at=now())
            db.add(rule)
        else:
            reactivating = mode == "bind" and not rule.enabled
            if reactivating or rule.tokens != tokens:
                rule.bound_at = now()
            if mode == "bind":
                rule.enabled = True
                rule.lot_title = title
            rule.tokens = tokens
        rule_status = "включена" if rule.enabled else "на паузе"
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            await state.clear()
            await message.answer("Привязка обновилась параллельно. Откройте меню и проверьте пакет.",
                                 reply_markup=markup([bk("Привязанные лоты", "pdt:open")]))
            return
    await state.clear()
    await message.answer(
        f"✅ <b>Привязка {rule_status}</b> • {html.escape(str(acc.username or ''))}\n\n"
        + listing_brief(lot, title) + f"\n✦ <b>{fmt(tokens)} токенов</b> за сделку. "
        "Копию с другим ID нужно привязать отдельно.",
        parse_mode="HTML", reply_markup=markup([bk("Привязанные лоты", "pdt:open")]),
    )


@router.callback_query(F.data == "pdt:info")
async def connection_info(call: CallbackQuery, state: FSMContext):
    account = await seller(call)
    if account is None:
        return
    await state.clear()
    await call.answer()
    base = mini_app_url()
    rows = []
    if base:
        url = f'{base.rstrip("/")}/paind-connect?{urlencode({"account": str(account.id)})}'
        rows.append([InlineKeyboardButton(text='Подключить / заменить админ-токен', web_app=WebAppInfo(url=url))])
    rows.append([bk('‹ Привязанные лоты', 'pdt:open')])
    hint = ('Откройте защищённую форму и вставьте токен. Не отправляйте его сообщением в Telegram.' if base
            else 'Защищённая форма отключена. Настройте Mini App или используйте секреты хостинга.')
    await edit(call, f'⚙️ <b>Подключение Paind Tokens</b>\n\nАккаунт Playerok: <b>{html.escape(account.username)}</b>\n'
                     f'UUID для настройки: <code>{account.id}</code>\n\n{hint}', markup(*rows))


@router.callback_query(F.data == "pdt:checks")
async def check_deals(call: CallbackQuery, state: FSMContext):
    account = await seller(call)
    if account is None:
        return
    await state.clear()
    labels = {"check_credit": "Сверить начисление", "check_notice": "Проверить чат покупателя",
              "check_status": "Проверить статус Playerok", "applying": "Идёт начисление или нужна сверка",
              "ready": "Ожидает отправки", "sending": "Идёт отправка или нужна сверка",
              "marking_sent": "Отмечается выполненной или нужна сверка"}
    async with svc().db() as db:
        records = (
            await db.scalars(select(PaindReceipt).where(
                PaindReceipt.account_id == account.id, PaindReceipt.state.in_(tuple(labels))
            ).limit(15))
        ).all()
    await call.answer()
    lines = [f"• <code>{html.escape(r.deal_id)}</code>: {labels[r.state]}" for r in records]
    text = "⚠️ <b>Сделки Paind Tokens</b>\n\n" + ("\n".join(lines) if lines else "Незавершённых сделок нет.")
    if lines:
        text += "\n\nПри сомнениях проверьте историю Paind и чат Playerok. Не повторяйте начисление вслепую."
    await edit(call, text, markup([bk("‹ Привязанные лоты", "pdt:open")]))
