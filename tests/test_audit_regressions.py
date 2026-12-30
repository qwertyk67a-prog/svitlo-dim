"""Audit regressions. Synthetic provider and Telegram only."""
import asyncio
import hashlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import alerts
import bot
import schedule_board
from address_history import observe
from test_house_reliability import _late_test_setup, address_entry
from test_alerts import fake_post, html_page, scoped_candidates, NOW

def test_failed_combined_address_delivery_is_retried(tmp_path, monkeypatch):
    path,current,sent=_late_test_setup(tmp_path,monkeypatch,{"1":"yes","2":"yes","3":"yes"})
    monkeypatch.setattr(bot,"COMPACT_DAILY_SCHEDULE",True)
    entry=address_entry(["GPV3.1"])
    entry.start_date="19.11.2026 20:15"
    entry.end_date="19.11.2026 23:30"
    async def home(_): return entry
    monkeypatch.setattr(alerts,"fetch_address_status",home)
    def refused(*args, **kwargs):
        raise RuntimeError("synthetic rejection")
    monkeypatch.setattr(bot,"telegram_send",refused)
    with pytest.raises(RuntimeError,match="Помилки Telegram"):
        asyncio.run(bot.once())
    assert "2026-11-19:GPV3.1:view" not in bot.state_read(path)
    def accepted(_token,_chat,text,**kwargs):
        sent.append(text)
        return 9
    monkeypatch.setattr(bot,"telegram_send",accepted)
    asyncio.run(bot.once())
    asyncio.run(bot.once())
    assert len(sent)==1 and "20:15–23:30" in sent[0]

def test_address_disappearance_and_multiple_windows_are_kept_in_announced_sum():
    now=datetime(2026,12,26,11,5,tzinfo=bot.KYIV)
    state={}
    def entry(start="",end=""):
        return SimpleNamespace(sub_type="аварія" if start else "", outage_type="2",
                               start_date=start,end_date=end,group_ids=["GPV3.1"])
    rows=observe(state,entry("26.12.2026 10:00","26.12.2026 12:00"),now-timedelta(minutes=5))
    labels={"1":"00-12","2":"12-24"}
    slots=dict.fromkeys(labels,"yes")
    a,_,_=bot.current_day_view(now.date(),slots,labels,(now.replace(hour=10,minute=0),now.replace(hour=12,minute=0)),now,False,{},rows)
    rows=observe(state,entry(),now)
    b,block,_=bot.current_day_view(now.date(),slots,labels,(None,None),now,False,a,rows)
    assert "10:00–12:00" in block and "знято з джерела" in block and "(2 год)" in block
    rows=observe(state,entry("26.12.2026 13:00","26.12.2026 14:00"),now.replace(hour=13,minute=5))
    c,block,_=bot.current_day_view(now.date(),slots,labels,(None,None),now.replace(hour=13,minute=5),False,b,rows)
    assert "10:00–12:00" in block and "13:00–14:00" in block and "(3 год)" in block
    assert "не фактична тривалість" in block

def test_address_overlap_with_possible_schedule_keeps_source():
    now=datetime(2026,12,26,11,tzinfo=bot.KYIV)
    start,end=now.replace(hour=0),now.replace(hour=12)
    _,text,_=bot.current_day_view(now.date(),{"1":"mno","2":"yes"},
             {"1":"00-12","2":"12-24"},(start,end),now,False,{})
    assert "окреме повідомлення" in text

def test_official_area_blackout_replays_missed_recent_inline_headline():
    text="‼️<b>Прикладщина:</b> сталася аварія. З ночі область без світла.<br>Енергетики працюють."
    p=fake_post(51,text,NOW)
    state={"official:last_id":51,"official:post_hashes":{"51":"old"}}
    candidates=scoped_candidates(html_page([p]),state,NOW)
    assert any(x[3] and "знеструмлення" in x[3] for x in candidates)
    for _,key,value,_ in candidates:
        state[key]=value
    assert not [x for x in scoped_candidates(html_page([p]),state,NOW) if x[3]]
    assert alerts.regional_event(fake_post(52,"Прикладщина: не запроваджено екстрені відключення")) is None

def test_pin_repairs_actual_text_without_digest_change():
    text="correct"
    state={"board:pin":{"id":12,"pinned":True,"digest":hashlib.sha256(text.encode()).hexdigest()}}
    calls=[]
    def call(method,**params):
        calls.append(method)
        return {"pinned_message":{"message_id":12,"text":"wrong"}} if method=="getChat" else True
    schedule_board.update_pin(state,text,"-1",call,None,lambda:None)
    assert calls==["getChat","editMessageText"]

def test_missing_message_id_is_not_a_success(monkeypatch):
    monkeypatch.setattr(bot.requests,"post",lambda *a,**k:SimpleNamespace(status_code=200,
                json=lambda:{"ok":True,"result":{}}))
    with pytest.raises(RuntimeError,match="message_id"):
        bot.telegram_send("synthetic","-1","hello")

def test_permission_error_preserves_subscription():
    from optional_schedules import notify_subscriptions
    from schedule_board import APIError
    homes={"primary":("Дім","-1",{})}
    state={"subscriptions":{"1":{"primary":{"daily":"digest"}}}}
    def call(*args,**kw): raise APIError("getChatMember",403,"no rights")
    asyncio.run(notify_subscriptions(homes,state,call,None,lambda:None,{},[],None,NOW,False))
    assert state["subscriptions"]["1"]["primary"]=={"daily":"digest"}

def test_missing_published_queue_is_degraded_not_cancelled(tmp_path, monkeypatch):
    path,current,sent=_late_test_setup(tmp_path,monkeypatch,{"1":"yes","2":"yes","3":"no"})
    monkeypatch.setattr(bot,"COMPACT_DAILY_SCHEDULE",True)
    monkeypatch.setenv("TELEGRAM_SCHEDULE_BOARD","true")
    monkeypatch.setenv("CHECK_SOURCE_HEALTH","true")
    output=tmp_path/"output"
    monkeypatch.setenv("GITHUB_OUTPUT",str(output))
    pins=[]
    monkeypatch.setattr(schedule_board,"update_pin",lambda *args:pins.append(args[1]))
    asyncio.run(bot.once())
    original=bot.get_schedule
    async def missing(*args):
        source,groups=await original(*args)
        for rows in source.fact.days.values():
            rows["GPV2.1"] = rows.pop("GPV3.1")
        return source,groups
    monkeypatch.setattr(bot,"get_schedule",missing)
    with pytest.raises(RuntimeError,match="missing_daily_group"):
        asyncio.run(bot.once())
    assert "daily=failed" in output.read_text()
    assert "недоступні" in pins[-1] and "20:00–24:00" in pins[-1]

def test_multi_address_records_are_preserved():
    from provider_transport import parse_homes
    data=parse_homes({"data":{"1":[
        {"sub_type_reason":["GPV3.1"],"start_date":"26.12.2026 10:00","end_date":"26.12.2026 12:00","sub_type":"аварія"},
        {"sub_type_reason":["GPV3.1"],"start_date":"26.12.2026 13:00","end_date":"26.12.2026 14:00","sub_type":"планові роботи"},
    ]}})
    rows=observe({},data.houses["1"],datetime(2026,12,26,11,tzinfo=bot.KYIV))
    assert len(rows)==2 and {r["category"] for r in rows}=={"fault","repair"}

def test_future_reminder_catchup_never_sent_after_start():
    from house_reliability import due_reminders
    now=datetime(2026,11,19,19,53,tzinfo=bot.KYIV)
    stamp=str(int(now.replace(hour=0,minute=0).timestamp()))
    source=SimpleNamespace(fact=SimpleNamespace(days={stamp:{"GPV3.1":{"1":"yes","2":"no"}}}),
                           preset=SimpleNamespace(time_zone={"1":"00-20","2":"20-24"}))
    result=due_reminders(source,"GPV3.1",now,(20,),{},bot.parse_verified,catch_up=True)
    assert len(result)==1 and result[0][1]=="⏰ до відключення ≈ 7 хв."
    assert not due_reminders(source,"GPV3.1",now.replace(hour=20,minute=0),(20,),{},bot.parse_verified,catch_up=True)
