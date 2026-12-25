"""Offline regression: real Telegram updates, native market parser, isolated SQL, mock I/O."""
from datetime import timedelta
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import Update
from aiogram.client.session.base import BaseSession
from sqlalchemy import select
from app import accounts_ui, handlers, paind_tokens as paind, paind_tokens_ui as ui
from app.accounts_manager import UniversalAccountLotRule, UniversalGame
from plugins import universal_accounts
from app.models import TelegramUser, PluginState
from playerokapi import parser
from playerokapi.account import Account
from test_paind_playerok import setup

SALE = '10000000-0000-4000-8000-000000000001'
LIVE = '10000000-0000-4000-8000-000000000002'
LIVE2 = '10000000-0000-4000-8000-000000000003'
TITLE = '⚡ API доступа к моделям — токены для работы в IDE'
class Wire(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
    async def close(self): pass
    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        return True
    async def stream_content(self, *args, **kwargs):
        if False: yield b''

class Market:
    def __init__(self, owner):
        self.rows = {i: {'__typename':'MyItemProfile','id':i,'slug':i[-8:]+'-tokens','name':TITLE,
                         'status':s,'price':p,'user':{'id':owner,'username':'fyr1ce'}}
                     for i,s,p in [(SALE,'SOLD',149),(LIVE,'APPROVED',299),(LIVE2,'APPROVED',649)]}
        self.sdk = object.__new__(Account)
        self.sdk.id = owner
        self.sdk.base_url = 'https://playerok.invalid'
        self.sdk.request = self.request
    def request(self, method, url, headers, payload):
        assert payload['operationName'] == 'items'
        filt = json.loads(payload['variables'])['filter']
        assert filt['userId'] == self.sdk.id
        rows = [r for r in self.rows.values() if not filt['status'] or r['status'] in filt['status']]
        return NS(json=lambda:{'data':{'items':{'edges':[{'node':r} for r in rows], 'pageInfo':{'hasNextPage':False}}}})
    async def call(self, method, **kw):
        assert method == 'get_my_items'
        return self.sdk.get_my_items(**kw)
    async def get_item(self, item_id):
        return parser.item_by_typename(self.rows[item_id])

@pytest_asyncio.fixture
async def flow(setup, monkeypatch):
    db, seller, _, api, ctx, orders = setup
    async with db() as s:
        user = await s.get(TelegramUser,1)
        user.active_account_id = seller.id
        s.add(PluginState(account_id=seller.id,plugin_id='paind_tokens',enabled=True))
        await s.commit()
    market = Market(seller.playerok_user_id)
    monkeypatch.setattr(handlers, 'services', NS(db=db, gateway=NS(get_client=AsyncMock(return_value=market))))
    wire = Wire()
    bot = Bot('123456:offline_test',session=wire)
    dp = Dispatcher()
    dp.include_router(accounts_ui.router)  # same relative order as the production bot
    dp.include_router(ui.router)
    uid = 0
    async def act(kind, value):
        nonlocal uid
        uid += 1
        human = {'id':1,'is_bot':False,'first_name':'Test'}
        msg = {'date':1700000000,'chat':{'id':1,'type':'private'},'message_id':uid,'from':human}
        if kind == 'text':
            raw = {'message':{**msg,'text':value}}
        else:
            raw = {'callback_query':{'id':str(uid),'from':human,'chat_instance':'1',
                                     'message':{**msg,'text':'panel'},'data':value}}
        wire.calls.clear()
        await dp.feed_update(bot,Update.model_validate({'update_id':uid,**raw},context={'bot':bot}))
        return next((m for m in reversed(wire.calls) if isinstance(m,(EditMessageText,SendMessage))), None)
    try: yield NS(act=act,market=market,db=db,seller=seller,api=api,ctx=ctx,orders=orders)
    finally:
        for router in (ui.router, accounts_ui.router):
            dp.sub_routers.remove(router)
            router._parent_router=None
        await dp.storage.close()
        await wire.close()

def choices(msg):
    return [b for row in msg.reply_markup.inline_keyboard for b in row if b.callback_data.startswith('pdt:lot:')]

def sale(f, did, item_id, date):
    return parser.item_deal({'id':did,'status':'PAID','direction':'OUT','createdAt':date.isoformat(),
       'item':{**f.market.rows[item_id],'status':'SOLD'},'user':{'id':'buyer'},'chat':{'id':'chat-1'}})

@pytest.mark.asyncio
async def test_picker_distinguishes_same_title_and_confirms_exact_id(flow):
    f = flow
    items = choices(await f.act('call','pdt:pick'))
    assert len(items) == 2, 'sold copy must not be bindable'
    assert len({x.text for x in items}) == 2, 'same-title live items must be distinguishable'
    button = next(b for b in items if LIVE[-8:] in b.text)
    assert '299' in button.text
    prompt = await f.act('call',button.callback_data)
    assert LIVE in prompt.text
    saved = await f.act('text','35 000 000')
    assert LIVE in saved.text
    async with f.db() as s:
        row = await s.get(paind.PaindRule,(f.seller.id,LIVE))
        assert row and row.enabled and row.tokens==35_000_000
        assert await s.get(paind.PaindRule,(f.seller.id,SALE)) is None
        assert await s.get(paind.PaindRule,(f.seller.id,LIVE2)) is None
    d1 = sale(f,'fixture-deal',LIVE,paind.now()+timedelta(seconds=1))
    d2 = sale(f,'fixture-other',LIVE2,paind.now()+timedelta(seconds=1))
    f.orders.update({d1.id:d1,d2.id:d2})
    assert await paind.on_deal(f.ctx,d2) is False
    assert await paind.on_deal(f.ctx,d1) is True
    assert await paind.on_deal(f.ctx,d1) is True
    f.api.create.assert_awaited_once_with('seller','buyer',d1.id,35_000_000)

@pytest.mark.asyncio
async def test_explicit_rebind_reactivates_rule_but_not_earlier_deal(flow):
    f=flow
    f.market.rows={LIVE:f.market.rows[LIVE]}
    old=paind.now()-timedelta(days=2)
    async with f.db() as s:
        s.add(paind.PaindRule(account_id=f.seller.id,lot_id=LIVE,lot_title='Previous title',tokens=35000000,
                             enabled=False,auto_sent=False,bound_at=old))
        await s.commit()
    btn,=choices(await f.act('call','pdt:pick'))
    await f.act('call',btn.callback_data)
    await f.act('text','35000000')
    async with f.db() as s:
        rule=await s.get(paind.PaindRule,(f.seller.id,LIVE))
        assert rule.enabled and rule.lot_title==TITLE and not rule.auto_sent
    historical=sale(f,'old-deal',LIVE,old+timedelta(minutes=1))
    future=sale(f,'new-deal',LIVE,paind.now()+timedelta(seconds=1))
    f.orders.update({historical.id:historical,future.id:future})
    assert await paind.on_deal(f.ctx,historical) is True
    f.api.create.assert_not_awaited()
    assert await paind.on_deal(f.ctx,future) is True
    f.api.create.assert_awaited_once()

@pytest.mark.asyncio
async def test_edit_amount_does_not_unpause_existing_rule(flow):
    f=flow
    async with f.db() as s:
        r=await s.get(paind.PaindRule,(f.seller.id,'lot-1'))
        r.enabled=False
        await s.commit()
    rules=await f.act('call','pdt:open')
    cb=next(b.callback_data for row in rules.reply_markup.inline_keyboard for b in row if b.callback_data.startswith('pdt:rule:'))
    rule=await f.act('call',cb)
    edit=next(b.callback_data for row in rule.reply_markup.inline_keyboard for b in row if b.callback_data.startswith('pdt:amount:'))
    await f.act('call',edit)
    await f.act('text','45000000')
    async with f.db() as s:
        r=await s.get(paind.PaindRule,(f.seller.id,'lot-1'))
        assert r.tokens == 45000000 and not r.enabled

@pytest.mark.asyncio
async def test_changed_listing_is_rejected_if_sold_before_input(flow):
    f=flow
    f.market.rows={LIVE:f.market.rows[LIVE]}
    btn,=choices(await f.act('call','pdt:pick'))
    await f.act('call',btn.callback_data)
    f.market.rows[LIVE]['status']='SOLD'
    await f.act('text','35000000')
    async with f.db() as s:
        assert await s.get(paind.PaindRule,(f.seller.id,LIVE)) is None

@pytest.mark.asyncio
async def test_compare_universal_and_paind_on_a_distinct_id_with_matching_name(flow):
    f = flow
    async with f.db() as s:
        game = UniversalGame(account_id=f.seller.id, title="Offline game", slug="offline")
        s.add(game)
        await s.flush()
        gid = game.id
        s.add(UniversalAccountLotRule(account_id=f.seller.id,game_id=gid,lot_id=LIVE,lot_title="Old",enabled=False))
        await s.commit()
    # Use Universal's actual private Telegram action, not an invented SQL rule.
    saved = await f.act("call",f"uacc:lot:bind_confirm:{gid}:{LIVE}")
    assert LIVE in saved.text
    async with f.db() as s:
        rule = await s.scalar(select(UniversalAccountLotRule).where(
            UniversalAccountLotRule.account_id==f.seller.id, UniversalAccountLotRule.lot_id==LIVE))
        assert rule.enabled and rule.lot_title == TITLE
    btn=next(b for b in choices(await f.act("call","pdt:pick")) if LIVE[-8:] in b.text)
    await f.act("call",btn.callback_data)
    await f.act("text","35000000")
    different=sale(f,"fixture-different",LIVE2,paind.now()+timedelta(seconds=1))
    f.orders[different.id]=different
    assert await paind.on_deal(f.ctx,different) is False
    f.api.create.assert_not_awaited()
    f.ctx.notify.assert_not_awaited()
    # Universal enters its stock-check path despite a different ID/slug on the deal.
    await universal_accounts.on_deal(f.ctx,different)
    f.ctx.notify.assert_awaited_once()
    assert "Закончились аккаунты" in f.ctx.notify.call_args.args[0]

@pytest.mark.asyncio
async def test_same_active_bind_does_not_move_time_fence(flow):
    f=flow
    f.market.rows={LIVE:f.market.rows[LIVE]}
    old=paind.now()-timedelta(days=2)
    async with f.db() as s:
        s.add(paind.PaindRule(account_id=f.seller.id,lot_id=LIVE,lot_title=TITLE,tokens=35000000,
                             enabled=True,auto_sent=False,bound_at=old))
        await s.commit()
    btn,=choices(await f.act("call","pdt:pick"))
    await f.act("call",btn.callback_data)
    await f.act("text","35000000")
    async with f.db() as s:
        rule=await s.get(paind.PaindRule,(f.seller.id,LIVE))
        assert rule.bound_at.replace(tzinfo=old.tzinfo) == old and not rule.auto_sent

@pytest.mark.asyncio
async def test_foreign_detail_refused_even_for_stale_cached_selection(flow):
    f=flow
    f.market.rows={LIVE:f.market.rows[LIVE]}
    btn,=choices(await f.act("call","pdt:pick"))
    await f.act("call",btn.callback_data)
    f.market.rows[LIVE]["user"]={"id":"other-seller"}
    await f.act("text","35000000")
    async with f.db() as s:
        assert await s.get(paind.PaindRule,(f.seller.id,LIVE)) is None
