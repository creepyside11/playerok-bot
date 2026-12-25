"""One joined regression: private seller UI -> rule -> plugin manager poll -> single award."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Update
from aiogram.methods import EditMessageText, SendMessage
from sqlalchemy import delete
from app import handlers, paind_tokens as pt, paind_tokens_ui as ui
from app.models import TelegramUser
from test_paind_binding_native import Market, Wire, choices, LIVE
from test_paind_paid_poll import sale

@pytest.mark.asyncio
async def test_real_seller_binding_and_partial_paid_event_as_one_path(sale, monkeypatch):
    s = sale
    owner = s.acc.tg_user_id
    async with s.db() as db:
        # Start with no preseeded rule. The native Telegram form must create it.
        await db.execute(delete(pt.PaindRule).where(pt.PaindRule.account_id == s.acc.id))
        (await db.get(TelegramUser,owner)).active_account_id=s.acc.id
        await db.commit()
    inventory = Market(s.seller)
    item = inventory.rows.pop(LIVE)
    item.update(id=s.lot,name="35 млн токенов",slug="fixture-35m")
    inventory.rows[s.lot] = item
    monkeypatch.setattr(handlers, 'services', NS(db=s.db,gateway=NS(get_client=AsyncMock(return_value=inventory))))
    wire=Wire()
    bot=Bot('123456:offline_test',session=wire)
    dp=Dispatcher()
    dp.include_router(ui.router)
    async def feed(i, command, is_text=False):
        user={'id':owner,'is_bot':False,'first_name':'Test'}
        msg={'message_id':i,'date':1700000000,'chat':{'id':owner,'type':'private'},'from':user,'text':command}
        payload=({'message':msg} if is_text else {'callback_query':{'id':str(i),'from':user,'chat_instance':'1',
                                                                    'message':msg,'data':command}})
        wire.calls.clear()
        await dp.feed_update(bot,Update.model_validate({'update_id':i,**payload},context={'bot':bot}))
        return next(x for x in reversed(wire.calls) if isinstance(x,(EditMessageText,SendMessage)))
    try:
        # Includes panel entry, marketplace selection and the seller's amount message.
        panel=await feed(1,'pdt:open')
        pick=next(b.callback_data for row in panel.reply_markup.inline_keyboard for b in row if b.callback_data=='pdt:pick')
        picker=await feed(2,pick)
        selected=next(b.callback_data for b in choices(picker) if s.lot[-8:] in b.text)
        assert s.lot in (await feed(3,selected)).text
        assert s.lot in (await feed(4,'35 000 000',True)).text
    finally:
        dp.sub_routers.remove(ui.router)
        ui.router._parent_router=None
        await dp.storage.close()
        await wire.close()
    s.client.update_deal=AsyncMock(side_effect=lambda did,status:NS(id=did,status=status))
    s.full['createdAt']=s.short['createdAt']=pt.now().isoformat()
    s.full['item']['name']=s.short['item']['name']=item['name']
    # New native system payment notification, detail without chat, then repeated delivery of the event.
    s.from_list=False
    for _ in range(2):
        await s.wm._poll(s.acc)
    s.api.create.assert_awaited_once_with(s.seller,s.buyer,s.did,35_000_000)
    assert s.client.send_message.await_count==1 and s.client.send_message.await_args.args[0]==s.cid
    async with s.db() as db:
        r=await db.get(pt.PaindReceipt,(s.acc.id,s.did))
        assert (r.lot_id,r.state,r.tokens) == (s.lot,'delivered',35_000_000)
