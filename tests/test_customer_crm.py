from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from app.customer_crm import CustomerCRM, CustomerSync, Customer, CrmError, outgoing_record, validate_note
from app.db import init_db, make_engine, make_session_factory
from app.miniapp import MiniApp
from app.models import PlayerokAccount, TelegramUser
from app.plugin_system import PluginManager
from tests.test_miniapp import TOKEN, authorize
from tests.test_bot_dashboard import CaptureSession, message, callback
from app.bot_dashboard import create_dashboard_router
from app.bot_access import PrivateBotGuard
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation


def deal(id, buyer="b1", name="Alex", status="CONFIRMED", price=500, owner="seller", direction="OUT", age=0):
    return NS(id=id, direction=direction, status=status,
        created_at=(datetime.now(timezone.utc)-timedelta(days=age)).isoformat(),
        item=NS(name="Товар "+id, price=price, user=NS(id=owner)),
        user=NS(id=buyer, username=name, avatar_url="https://cdn.playerok.com/avatar.webp"),
        chat=NS(id="chat-"+buyer),
        obtaining_fields=[NS(value="secret-not-for-crm")], comment_from_buyer="private-payload")


def result(rows,more=False,cursor=None):
    return NS(deals=rows,page_info=NS(has_next_page=more,end_cursor=cursor))


@pytest.mark.asyncio
async def test_crm_ingestion_search_history_and_isolation(tmp_path,monkeypatch):
    engine=make_engine(f"sqlite+aiosqlite:///{tmp_path}/crm.db")
    await init_db(engine)
    db=make_session_factory(engine)
    try:
        async with db() as s:
            users=[TelegramUser(id=101),TelegramUser(id=102)]
            s.add_all(users);await s.flush()
            a=PlayerokAccount(tg_user_id=101,playerok_user_id="seller",username="DemoShop",cookies_encrypted="unused",user_agent="test")
            b=PlayerokAccount(tg_user_id=102,playerok_user_id="other",username="OtherShop",cookies_encrypted="unused",user_agent="test")
            s.add_all([a,b]);await s.flush()
            users[0].active_account_id=a.id;users[1].active_account_id=b.id
            await s.commit()
        d1=deal("d1")
        d2=deal("d2",price=300,age=1)
        d3=deal("d3",buyer="b2",name="Мария",status="PAID",price=200)
        d4=deal("d4",buyer="b2",name="Мария",status="ROLLED_BACK",price=100)
        client=NS(get_deals=AsyncMock(side_effect=[result([d1,d2,d3,deal("ignore",owner="other")],True,"next"),result([d1,d4,deal("in",direction="IN")])]))
        other=NS(get_deals=AsyncMock(return_value=result([deal("foreign",buyer="b1",name="Other Alex",owner="other")])))
        gateway=NS(get_client=AsyncMock(side_effect=lambda rec: client if rec.id==a.id else other))
        crm=CustomerCRM(db)
        from app import customer_crm as module
        monkeypatch.setattr(module,"SYNC_COOLDOWN",0)
        await crm.sync(a,gateway)
        customers=await crm.list(a.id)
        assert customers["summary"]=={"buyers":2,"repeat":1,"turnover":"800.00"}
        assert customers["imported"]==4
        first=(await crm.list(a.id,q="aLeX"))["items"][0]
        assert first["orders"]==2 and first["turnover"]=="800.00"
        assert (await crm.list(a.id,q="мАрИя"))["total"]==1
        assert (await crm.list(a.id,filter_="repeat"))["total"]==1
        assert (await crm.list(a.id,filter_="active"))["total"]==1
        assert (await crm.list(a.id,sort="turnover"))["items"][0]["id"]==first["id"]
        detail=await crm.update(a.id,first["id"],{"note":"Постоянный клиент","vip":True})
        assert len(detail["history"])==2 and detail["note"]=="Постоянный клиент"
        assert "secret-not-for-crm" not in str(detail) and "private-payload" not in str(detail)
        await crm.sync(b,gateway)
        with pytest.raises(LookupError): await crm.detail(b.id,first["id"])
        with pytest.raises(LookupError): await crm.update(b.id,first["id"],{"note":"wrong"})
        # Next window contains a changed deal plus a new name. Older deals stay.
        renamed=deal("d1",name="AlexNew",status="ROLLED_BACK",price=500)
        client.get_deals.side_effect=None;client.get_deals.return_value=result([renamed])
        await crm.sync(a,gateway)
        w=await crm.detail(a.id,first["id"])
        assert w["username"]=="AlexNew" and w["orders"]==2 and w["turnover"]=="300.00"
        assert w["vip"] and w["note"]=="Постоянный клиент"
        assert w["refunded"]==1
        assert (await crm.list(a.id,filter_="vip"))["total"]==1
        # Failure must not discard the saved history.
        client.get_deals.side_effect=RuntimeError("network unavailable")
        assert (await crm.sync(a,gateway))["syncError"]
        assert (await crm.detail(a.id,first["id"]))["orders"]==2
        app=MiniApp(db,gateway,PluginManager(db),TOKEN).create_app()
        base=f"/api/accounts/{a.id}/crm"
        async with TestClient(TestServer(app)) as http:
            assert (await http.get(base,headers=authorize(102))).status==404
            data=await (await http.get(base+"?filter=vip",headers=authorize())).json()
            assert data["items"][0]["id"]==first["id"]
            assert (await http.get(f"/api/accounts/{b.id}/crm/{first['id']}",headers=authorize(102))).status==404
            changed=await http.patch(f"{base}/{first['id']}",headers=authorize(),json={"note":"Заметка из Mini App","vip":False})
            assert changed.status==200 and (await changed.json())["note"]=="Заметка из Mini App"
            assert (await http.patch(f"{base}/{first['id']}",headers=authorize(),json={"note":"x"*1001})).status==400
        capture=CaptureSession()
        bot=Bot("12345:TEST-token",session=capture)
        dp=Dispatcher(storage=MemoryStorage(),events_isolation=SimpleEventIsolation())
        guard=PrivateBotGuard(frozenset())
        dp.message.outer_middleware(guard);dp.callback_query.outer_middleware(guard)
        dp.include_router(create_dashboard_router(db,gateway,NS(count_enabled=AsyncMock(return_value=0))))
        try:
            await dp.feed_update(bot,message(101,"/crm"))
            assert "AlexNew" in capture.calls[-1].rich_message.model_dump_json()
            await dp.feed_update(bot,callback(101,f"crm:customer:{first['id']}:0"))
            assert "Заметка из Mini App" in capture.calls[-1].rich_message.model_dump_json()
            await dp.feed_update(bot,callback(101,f"crm:note:{first['id']}"))
            await dp.feed_update(bot,message(101,"Обновлено в Telegram"))
            assert (await crm.detail(a.id,first["id"]))["note"]=="Обновлено в Telegram"
            await dp.feed_update(bot,callback(102,f"crm:customer:{first['id']}:0"))
            assert "Покупатель не найден" in capture.calls[-1].rich_message.model_dump_json()
        finally:
            await bot.session.close();await dp.storage.close()
    finally:
        await engine.dispose()


def test_record_and_note_validation():
    assert outgoing_record(deal("x",buyer="seller"),"seller") is None
    assert outgoing_record(deal("x",direction="IN"),"seller") is None
    assert outgoing_record(deal("x",owner="unrelated"),"seller") is None
    assert outgoing_record(deal("x",price=None),"seller").price is None
    with pytest.raises(CrmError):validate_note({"vip":"yes"})
    with pytest.raises(CrmError):validate_note({"note":"x"*1001})
