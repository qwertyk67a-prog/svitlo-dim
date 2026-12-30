"""Integration tests: one house, one recipient, persistent on-disk state."""
import asyncio
import hashlib
import hmac
import os
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import bot
from conftest import TEST_CONFIG
from bot import telegram_send as telegram_send_for_test

KYIV=ZoneInfo("Europe/Kyiv")


def fake_schedule(group="GPV3.1", days=2, has_week=False):
    today=datetime.now(KYIV).date()
    raw={}
    for i in range(days):
        day=today+timedelta(days=i)
        stamp=str(int(datetime(day.year,day.month,day.day,tzinfo=KYIV).timestamp()))
        raw[stamp]={group: {"1":"no","2":"yes"}}
    return SimpleNamespace(
        fact=SimpleNamespace(days=raw,update="12.11.2026 17:00"),
        preset=SimpleNamespace(time_zone={"1":"00-24","2":"12-24"},
                               is_active=has_week,groups={}),
    ),[group]


def setup(monkeypatch,path):
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN","token-for-test")
    monkeypatch.setenv("TELEGRAM_CHAT_ID","-100-test")
    monkeypatch.setenv("STATE_PATH",str(path))
    monkeypatch.setenv("ANNOUNCEMENTS_ENABLED","false")
    monkeypatch.setenv("REMINDER_MINUTES","0")
    monkeypatch.setenv("POWER_CONFIG_JSON", json.dumps(TEST_CONFIG, ensure_ascii=False))
    import alerts
    async def default_home(_private_address):
        return address_entry(["GPV3.1"])
    monkeypatch.setattr(alerts, "fetch_address_status", default_home)


def seed_state(path, content):
    from power_config import provider_config, checkpoint_namespace
    identity = checkpoint_namespace(
        provider_config(),
        os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        os.environ.get("TELEGRAM_CHAT_ID", ""),
    )
    path.write_text(json.dumps({"config:namespace": identity, **content}),
                    encoding="utf-8")


def test_successful_notification_persisted_when_next_one_fails(tmp_path,monkeypatch):
    state_file=tmp_path/"state.json"
    setup(monkeypatch,state_file)
    async def load(*_groups):return fake_schedule()
    monkeypatch.setattr(bot,"get_schedule",load)
    calls=[]
    def send(_token,_chat,text,deadline=None, **kwargs):
        calls.append(text)
        if len(calls)==2:
            raise RuntimeError("Network fails after first successful delivery")
        return 1
    monkeypatch.setattr(bot,"telegram_send",send)
    with pytest.raises(RuntimeError,match="Помилки Telegram"):
        asyncio.run(bot.once())
    stored=bot.state_read(state_file)
    day=datetime.now(KYIV).date()
    assert f"{day.isoformat()}:GPV3.1" in stored
    assert f"{(day+timedelta(days=1)).isoformat()}:GPV3.1" not in stored
    assert len(calls)==2


def test_unchanged_data_is_silent_across_restarts(tmp_path,monkeypatch):
    state_file=tmp_path/"state.json"
    setup(monkeypatch,state_file)
    async def load(*_groups):return fake_schedule(days=1)
    monkeypatch.setattr(bot,"get_schedule",load)
    calls=[]
    monkeypatch.setattr(bot,"telegram_send",
                        lambda _token,_chat,text,deadline=None, **kwargs:calls.append(text))
    asyncio.run(bot.once())
    assert len(calls)==1
    asyncio.run(bot.once())
    assert len(calls)==1


def address_entry(groups):
    return SimpleNamespace(
        group_ids=groups, outage_type="", start_date=None,
        end_date=None, sub_type=None,
    )


def setup_address(monkeypatch):
    import alerts
    current = {"queues": ["GPV3.1"]}

    async def lookup(_secret):
        return address_entry(current["queues"])

    monkeypatch.setattr(alerts, "fetch_address_status", lookup)
    return current


def test_added_queue_produces_notice_and_both_schedules(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    current = setup_address(monkeypatch)
    current["queues"] = ["GPV3.1", "GPV5.1"]
    requested = []

    async def load(group_ids):
        requested.append(tuple(group_ids))
        today = datetime.now(KYIV).date()
        stamp = str(int(datetime(today.year, today.month, today.day, tzinfo=KYIV).timestamp()))
        source = SimpleNamespace(
            preset=SimpleNamespace(time_zone={"1":"00-24","2":"12-24"},
                                   is_active=False, groups={}),
            fact=SimpleNamespace(
                days={stamp: {
                    "GPV3.1": {"1":"no", "2":"yes"},
                    "GPV5.1": {"1":"yes", "2":"no"},
                }},
                update="12.11.2026 21:00"
            ),
        )
        return source, list(group_ids)

    monkeypatch.setattr(bot, "get_schedule", load)
    calls=[]
    monkeypatch.setattr(
        bot, "telegram_send",
        lambda _t, _c, text, deadline=None, **kwargs: calls.append(text),
    )

    asyncio.run(bot.once())
    assert requested == [("GPV3.1", "GPV5.1")]
    assert len(calls) == 2
    assert sum("Змінилися коди графіка" in m or "Уточнено черги" in m for m in calls) == 0
    assert any("Черга 5.1" in m and "Графік відключень" in m for m in calls)
    assert any("Черга 3.1" in m and "Графік відключень" in m for m in calls)
    stored = bot.state_read(state_file)
    assert stored["house:groups"] == ["GPV3.1","GPV5.1"]
    assert not stored.get("house:queue_hold")

    asyncio.run(bot.once())
    assert len(calls) == 2


def test_removed_queue_keeps_remaining_schedule_and_one_notice(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    current = setup_address(monkeypatch)
    current["queues"] = ["GPV5.1"]
    seed_state(state_file, {
        "house:groups": ["GPV3.1", "GPV5.1"],
        "2026-01-01:GPV3.1": {"status":"outages","digest":"old"},
    })

    async def load(group_ids):
        return fake_schedule(group="GPV5.1", days=1)
    monkeypatch.setattr(bot, "get_schedule", load)
    calls=[]
    monkeypatch.setattr(
        bot, "telegram_send",
        lambda _t,_c,text,deadline=None, **kwargs: calls.append(text)
    )
    asyncio.run(bot.once())
    assert len(calls) == 2
    assert "Вилучено: GPV3.1" in calls[0]
    assert any("Черга 5.1" in m for m in calls)
    asyncio.run(bot.once())
    assert len(calls) == 2


def test_missing_address_data_never_sends_false_queue_change(tmp_path, monkeypatch):
    state_file=tmp_path/"state.json"
    setup(monkeypatch, state_file)
    current=setup_address(monkeypatch)
    current["queues"]=[]
    calls=[]
    monkeypatch.setattr(
        bot,"telegram_send",
        lambda _t,_c,text,deadline=None, **kwargs: calls.append(text)
    )
    async def should_not_run(*args):
        raise AssertionError("No queue schedule should be sent without confirmation")
    monkeypatch.setattr(bot,"get_schedule",should_not_run)
    with pytest.raises(RuntimeError, match="address_lookup"):
        asyncio.run(bot.once())
    assert calls == []
    assert "house:groups" not in json.loads(state_file.read_text())


def test_failed_queue_notice_retries_but_schedules_continue(tmp_path,monkeypatch):
    state_file=tmp_path/"state.json"
    setup(monkeypatch,state_file)
    current=setup_address(monkeypatch)
    current["queues"]=["GPV5.1"]
    seed_state(state_file, {"house:groups":["GPV3.1"]})
    calls=[]
    async def load(groups):
        return fake_schedule(group="GPV5.1",days=1)
    monkeypatch.setattr(bot,"get_schedule",load)

    def send(_t,_c,text,deadline=None, **kwargs):
        calls.append(text)
        if "Змінилися коди графіка" in text:
            raise RuntimeError("Telegram unavailable for queue-change notice")
    monkeypatch.setattr(bot,"telegram_send",send)
    with pytest.raises(RuntimeError,match="Помилки Telegram"):
        asyncio.run(bot.once())
    assert any("Графік відключень" in x for x in calls)
    assert bot.state_read(state_file)["house:groups"] == ["GPV3.1"]
    # The schedule was delivered once; the one-time queue notice is retried.
    monkeypatch.setattr(bot,"telegram_send",
                        lambda _t,_c,text,deadline=None, **kwargs: calls.append(text))
    asyncio.run(bot.once())
    assert sum("Змінилися коди графіка" in x for x in calls) == 2
    assert sum("Графік відключень" in x for x in calls) == 1


def test_migrating_old_queue_hold_does_not_pause_anymore(tmp_path,monkeypatch):
    state_file=tmp_path/"state.json"
    setup(monkeypatch,state_file)
    current=setup_address(monkeypatch)
    current["queues"]=["GPV5.1","GPV3.1"]
    seed_state(state_file, {
        "house:queue_hold": {
            "groups":["GPV5.1"], "notified":True,"code":"old-code"
        }
    })
    async def load(groups):
        return fake_schedule(group="GPV3.1",days=1)
    monkeypatch.setattr(bot,"get_schedule",load)
    calls=[]
    monkeypatch.setattr(bot,"telegram_send",
                        lambda _t,_c,text,deadline=None, **kwargs:calls.append(text))
    asyncio.run(bot.once())
    assert "house:queue_hold" not in json.loads(state_file.read_text())
    assert not any("5.1" in m and "Додано" in m for m in calls)
    assert any("Графік відключень" in m for m in calls)



class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 11, 19, 20, 30, tzinfo=tz or KYIV)


def _late_schedule(slots):
    day=_FixedDatetime.now(KYIV).date()
    stamp=str(int(datetime(day.year,day.month,day.day,tzinfo=KYIV).timestamp()))
    return SimpleNamespace(
        preset=SimpleNamespace(
            is_active=False,
            time_zone={"1":"00-12","2":"12-20","3":"20-24"},
            groups={},
        ),
        fact=SimpleNamespace(days={stamp:{"GPV3.1":slots}},
                             update="19.11.2026 20:28"),
    ),["GPV3.1"]


def _late_test_setup(tmp_path,monkeypatch,initial):
    path=tmp_path/"late_state.json"
    setup(monkeypatch,path)
    monkeypatch.setattr(bot,"datetime",_FixedDatetime)
    current={"source":initial}
    async def load(*_groups):
        return _late_schedule(current["source"])
    monkeypatch.setattr(bot,"get_schedule",load)
    sent=[]
    monkeypatch.setattr(bot,"telegram_send",
                        lambda _t,_c,body,deadline=None, **kwargs:sent.append(body))
    return path,current,sent


def test_outage_published_after_it_ended_is_silent(tmp_path,monkeypatch):
    path,current,sent=_late_test_setup(
        tmp_path,monkeypatch,
        {"1":"no","2":"no","3":"yes"},
    )
    asyncio.run(bot.once())
    asyncio.run(bot.once())
    assert sent == []
    state=bot.state_read(path)
    key="2026-11-19:GPV3.1"
    assert state[key]["status"]=="historical_only"
    # The next update adds an ongoing outage. Only that new information matters.
    current["source"]={"1":"no","2":"no","3":"no"}
    asyncio.run(bot.once())
    assert len(sent)==1
    assert "Графік відключень" in sent[0]
    assert "час відключення вже настав" in sent[0]


def test_outage_start_past_but_end_future_triggers_notice(tmp_path,monkeypatch):
    path,current,sent=_late_test_setup(
        tmp_path,monkeypatch,
        {"1":"yes","2":"yes","3":"no"},
    )
    asyncio.run(bot.once())
    assert len(sent)==1
    assert "20:00–24:00" in sent[0]
    assert "час відключення вже настав" in sent[0]


def test_past_only_change_does_not_repeat_sent_ongoing_schedule(tmp_path,monkeypatch):
    path,current,sent=_late_test_setup(
        tmp_path,monkeypatch,
        {"1":"no","2":"yes","3":"no"},
    )
    asyncio.run(bot.once())
    assert len(sent)==1
    current["source"]={"1":"yes","2":"yes","3":"no"}
    asyncio.run(bot.once())
    assert len(sent)==1
    asyncio.run(bot.once())
    assert len(sent)==1


def test_today_schedule_removes_active_outage_and_notifies(tmp_path,monkeypatch):
    path,current,sent=_late_test_setup(
        tmp_path,monkeypatch,
        {"1":"yes","2":"yes","3":"no"},
    )
    asyncio.run(bot.once())
    assert len(sent)==1
    current["source"]={"1":"no","2":"yes","3":"yes"}
    asyncio.run(bot.once())
    assert len(sent)==2
    assert "На решту дня" in sent[1]
    assert "скасовано" in sent[1]
    asyncio.run(bot.once())
    assert len(sent)==2


def test_only_old_finished_outage_added_to_new_graph_no_notice(
        tmp_path,monkeypatch):
    path,current,sent=_late_test_setup(
        tmp_path,monkeypatch,
        {"1":"yes","2":"yes","3":"yes"},
    )
    asyncio.run(bot.once())
    assert sent == []
    current["source"]={"1":"no","2":"yes","3":"yes"}
    asyncio.run(bot.once())
    assert sent == []


def test_address_api_failure_uses_last_verified_queues(tmp_path, monkeypatch):
    """The address endpoint is not a single point of failure."""
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    setup_address(monkeypatch)
    import alerts
    async def unavailable(_secret):
        raise RuntimeError("provider temporary error")
    monkeypatch.setattr(alerts, "fetch_address_status", unavailable)
    seed_state(state_file, {
        "house:groups": ["GPV3.1"],
        "house:last_verified_at": datetime.now(KYIV).replace(
            minute=0, second=0, microsecond=0).isoformat(),
    })
    checked = []
    async def schedules(groups):
        checked.append(groups)
        return fake_schedule(days=1)
    monkeypatch.setattr(bot, "get_schedule", schedules)
    messages = []
    monkeypatch.setattr(bot, "telegram_send",
                        lambda _t, _c, msg, deadline=None, **kwargs: messages.append(msg))
    with pytest.raises(RuntimeError, match="address_lookup"):
        asyncio.run(bot.once())
    assert checked == [("GPV3.1",)]
    assert len(messages) == 1 and "Орієнтовний графік" in messages[0]


def test_address_failure_without_cache_does_not_invent_group(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    setup_address(monkeypatch)
    import alerts
    async def unavailable(_secret):
        raise RuntimeError("provider temporary error")
    monkeypatch.setattr(alerts, "fetch_address_status", unavailable)
    called = []
    async def schedules(*args):
        called.append(args)
        return fake_schedule()
    monkeypatch.setattr(bot, "get_schedule", schedules)
    with pytest.raises(RuntimeError, match="address_lookup"):
        asyncio.run(bot.once())
    assert called == []


def test_no_address_is_disabled_unless_explicitly_approved(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    monkeypatch.delenv("POWER_CONFIG_JSON")
    called = []
    async def schedules(*args):
        called.append(args)
        return fake_schedule()
    monkeypatch.setattr(bot, "get_schedule", schedules)
    with pytest.raises(RuntimeError, match="POWER_CONFIG_JSON"):
        asyncio.run(bot.once())
    assert called == []


def test_dry_run_never_sends_telegram(tmp_path, monkeypatch):
    state_file = tmp_path / "dry-run-only.json"
    setup(monkeypatch, state_file)
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    async def schedules(*_groups):
        return fake_schedule(days=1)
    monkeypatch.setattr(bot, "get_schedule", schedules)
    monkeypatch.setattr(bot, "telegram_send",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            AssertionError("DRY_RUN must never send")))
    asyncio.run(bot.once())
    assert not state_file.exists()


def test_dry_run_does_not_change_existing_state(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    monkeypatch.setenv("DRY_RUN", "true")
    state_file.write_text('{"unchanged": true}', encoding="utf-8")
    async def schedules(*_groups):
        return fake_schedule(days=1)
    monkeypatch.setattr(bot, "get_schedule", schedules)
    monkeypatch.setattr(bot, "telegram_send",
                        lambda *_a, **_k: (_ for _ in ()).throw(
                            AssertionError("No Telegram calls in dry-run")))
    asyncio.run(bot.once())
    assert json.loads(state_file.read_text()) == {"unchanged": True}


def test_active_emergency_marks_daily_schedule_as_conditional(tmp_path,monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch,state_file)
    seed_state(state_file, {
        "official:status:emergency:region":{"status":"active"},
    })
    async def load(*_groups):
        return fake_schedule(days=1)
    monkeypatch.setattr(bot,"get_schedule",load)
    messages=[]
    monkeypatch.setattr(bot,"telegram_send",
                        lambda _t,_c,txt,deadline=None, **kwargs: messages.append(txt))
    asyncio.run(bot.once())
    assert len(messages)==1
    assert "погодинний графік може не діяти" in messages[0]


def test_official_feed_error_marks_action_failed_after_schedule_delivery(
        tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch,state_file)
    monkeypatch.setenv("ANNOUNCEMENTS_ENABLED","true")
    setup_address(monkeypatch)
    import alerts
    monkeypatch.setattr(alerts,"fetch_official_page",
                        lambda: (_ for _ in ()).throw(RuntimeError("WAF")))
    async def load(group_ids):
        return fake_schedule(days=1)
    monkeypatch.setattr(bot,"get_schedule",load)
    messages=[]
    monkeypatch.setattr(bot,"telegram_send",
                        lambda _t,_c,txt,deadline=None, **kwargs: messages.append(txt))
    with pytest.raises(RuntimeError,match="official_feed"):
        asyncio.run(bot.once())
    assert messages  # Valid daily GPV was not blocked by official feed outage.


def test_regional_warning_survives_address_failure_without_repeating(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch,state_file)
    monkeypatch.setenv("ANNOUNCEMENTS_ENABLED","true")
    import alerts
    async def fail(_secret):
        raise RuntimeError("provider API offline")
    monkeypatch.setattr(alerts, "fetch_address_status", fail)
    now = datetime.now(KYIV)
    def news():
        return ('<div class="tgme_widget_message" data-post="sample_energy/999">'
                '<div class="tgme_widget_message_text">'
                'Прикладщина: запроваджено екстрені відключення'
                '</div><time datetime="' + now.isoformat() + '">x</time></div>')
    monkeypatch.setattr(alerts,"fetch_official_page",news)
    async def should_not_fetch(*args):
        raise AssertionError("No unverified GPV should be fetched")
    monkeypatch.setattr(bot, "get_schedule", should_not_fetch)
    messages=[]
    monkeypatch.setattr(bot,"telegram_send",
                        lambda _t,_c,txt,deadline=None, **kwargs: messages.append(txt))
    with pytest.raises(RuntimeError, match="address_lookup"):
        asyncio.run(bot.once())
    assert len(messages) == 1 and "екстрені відключення" in messages[0]
    with pytest.raises(RuntimeError, match="address_lookup"):
        asyncio.run(bot.once())
    assert len(messages) == 1


def test_multi_queue_schedule_disclaims_apartment_uncertainty(tmp_path,monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch,state_file)
    setup_address(monkeypatch)
    import alerts
    from types import SimpleNamespace
    async def two_queues(_secret):
        return SimpleNamespace(group_ids=["GPV5.1","GPV3.1"],
                               outage_type="",start_date=None,
                               end_date=None,sub_type=None)
    monkeypatch.setattr(alerts,"fetch_address_status",two_queues)
    async def load(groups):
        source, _ = fake_schedule(days=1)
        dt = datetime.now(KYIV).date()
        stamp = str(int(datetime(dt.year,dt.month,dt.day,tzinfo=KYIV).timestamp()))
        source.fact.days[stamp]["GPV5.1"] = dict(source.fact.days[stamp]["GPV3.1"])
        return source,list(groups)
    monkeypatch.setattr(bot,"get_schedule",load)
    sent=[]
    monkeypatch.setattr(bot,"telegram_send",
                        lambda _t,_c,text,deadline=None, **kwargs:sent.append(text))
    asyncio.run(bot.once())
    schedules=[x for x in sent if "Графік відключень" in x]
    assert len(schedules)==2
    assert all("Розподіл квартир між чергами не підтверджено" in x for x in schedules)


def test_stale_address_queue_is_not_used_as_current_schedule(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    import alerts
    async def unavailable(_secret):
        raise RuntimeError("address provider unavailable")
    monkeypatch.setattr(alerts, "fetch_address_status", unavailable)
    seed_state(state_file, {
        "house:groups": ["GPV3.1"],
        "house:last_verified_at": (
            datetime.now(KYIV) - timedelta(hours=30)
        ).isoformat(),
    })
    checked = []
    async def schedules(groups):
        checked.append(groups)
        return fake_schedule(days=1)
    monkeypatch.setattr(bot, "get_schedule", schedules)
    with pytest.raises(RuntimeError, match="address_lookup"):
        asyncio.run(bot.once())
    assert checked == []


def test_address_event_failure_is_reported_as_incomplete_run(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    import alerts
    def failed_event(*_args, **_kwargs):
        raise RuntimeError("event decode failed")
    monkeypatch.setattr(alerts, "address_decision", failed_event)
    async def schedules(groups):
        return fake_schedule(days=1)
    monkeypatch.setattr(bot, "get_schedule", schedules)
    delivered = []
    monkeypatch.setattr(bot, "telegram_send",
                        lambda *_args, **_kwargs: delivered.append(True))
    with pytest.raises(RuntimeError, match="address_events"):
        asyncio.run(bot.once())
    # Other valid notices are still sent and checkpointed.
    assert delivered


def test_malformed_published_daily_table_fails_instead_of_silent_success(
        tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    async def broken_schedule(*_args):
        source, groups = fake_schedule(days=1)
        day_key = next(iter(source.fact.days))
        source.fact.days[day_key][groups[0]] = {"1": "unrecognized", "2": "yes"}
        return source, groups
    monkeypatch.setattr(bot, "get_schedule", broken_schedule)
    sent = []
    monkeypatch.setattr(bot, "telegram_send",
                        lambda *_args, **_kwargs: sent.append(True))
    with pytest.raises(RuntimeError, match="invalid_daily_fact"):
        asyncio.run(bot.once())
    assert sent == []


def test_missing_unpublished_daily_table_is_not_a_source_error(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    async def unpublished(*_args):
        source, groups = fake_schedule(days=1)
        source.fact.days = {}
        return source, groups
    monkeypatch.setattr(bot, "get_schedule", unpublished)
    monkeypatch.setattr(bot, "telegram_send",
                        lambda *_args, **_kwargs: pytest.fail("Unexpected Telegram notice"))
    asyncio.run(bot.once())


def test_unresolved_official_event_is_visible_failure_but_others_deliver(
        tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    setup(monkeypatch, state_file)
    monkeypatch.setenv("ANNOUNCEMENTS_ENABLED", "true")
    import alerts

    monkeypatch.setattr(alerts, "fetch_official_page", lambda: "<html></html>")
    monkeypatch.setattr(alerts, "region_candidates", lambda *_args, **_kwargs: [
        (801, "official:unresolved:801",
         {"status": "unresolved", "published": datetime.now(KYIV).isoformat()},
         "Неоднозначна офіційна подія"),
        (802, "official:status:area:region",
         {"status": "active", "published": datetime.now(KYIV).isoformat()},
         "Інше підтверджене офіційне повідомлення"),
    ])

    async def load(*_groups):
        return fake_schedule(days=1)
    monkeypatch.setattr(bot, "get_schedule", load)
    sent = []
    monkeypatch.setattr(bot, "telegram_send",
                        lambda _token, _chat, message, deadline=None, **kwargs:
                        sent.append(message))
    with pytest.raises(RuntimeError, match="ambiguous_official_incident"):
        asyncio.run(bot.once())
    assert "Неоднозначна офіційна подія" in sent
    assert "Інше підтверджене офіційне повідомлення" in sent
    saved = bot.state_read(state_file)
    assert saved["official:unresolved:801"]["status"] == "unresolved"
    assert saved["official:status:area:region"]["status"] == "active"


def test_invalid_date_preserves_delivery_of_valid_day(tmp_path, monkeypatch):
    setup(monkeypatch, tmp_path / "state.json")
    source, groups = fake_schedule(days=1)
    source.fact.days["invalid"] = {}

    async def schedules(_groups):
        return source, groups

    monkeypatch.setattr(bot, "get_schedule", schedules)
    sent = []
    monkeypatch.setattr(bot, "telegram_send",
                        lambda _t, _c, msg, deadline=None, **kwargs: sent.append(msg))
    with pytest.raises(RuntimeError, match="invalid_daily_timestamp"):
        asyncio.run(bot.once())
    assert len(sent) == 1


@pytest.mark.parametrize("labels", [
    {"1": "00-12"}, {"1": "01-24"}, {"1": "00-13", "2": "12-24"},
])
def test_live_schedule_rejects_incomplete_clock(monkeypatch, labels):
    import provider_transport
    source, groups = fake_schedule(days=1)
    source.preset.time_zone = labels

    async def load(_config):
        return source

    monkeypatch.setattr(provider_transport, "get_schedule", load)
    with pytest.raises(RuntimeError, match="Часові інтервали"):
        asyncio.run(bot.get_schedule(groups))


def test_queue_cache_after_failed_queue_change(tmp_path, monkeypatch):
    import alerts
    path = tmp_path / "state.json"
    setup(monkeypatch, path)
    seed_state(path, {"house:groups": ["GPV2.1"]})
    checked = []

    async def schedules(groups):
        checked.append(groups)
        return fake_schedule(days=0)

    def failed(*args, **kwargs):
        raise RuntimeError("Delivery failed")

    monkeypatch.setattr(bot, "get_schedule", schedules)
    monkeypatch.setattr(bot, "telegram_send", failed)
    with pytest.raises(RuntimeError, match="Помилки Telegram"):
        asyncio.run(bot.once())

    async def unavailable(_address):
        raise RuntimeError("Address endpoint unavailable")

    monkeypatch.setattr(alerts, "fetch_address_status", unavailable)
    sent = []
    monkeypatch.setattr(bot, "telegram_send",
                        lambda _t, _c, msg, deadline=None, **kwargs: sent.append(msg))
    with pytest.raises(RuntimeError, match="address_lookup"):
        asyncio.run(bot.once())
    assert checked == [("GPV3.1",), ("GPV3.1",)]
    assert sent == []
    assert bot.state_read(path)["house:groups"] == ["GPV2.1"]


def test_compact_daily_new_cancel_resumed_and_unchanged(tmp_path, monkeypatch):
    _, current, sent = _late_test_setup(tmp_path, monkeypatch, {"1":"yes","2":"yes","3":"no"})
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    asyncio.run(bot.once())
    current["source"]["3"] = "yes"
    asyncio.run(bot.once())
    current["source"]["3"] = "no"
    asyncio.run(bot.once())
    asyncio.run(bot.once())
    assert sent == [
        "Чт 19.11 (4 год)\n• 20:00–24:00",
        "Чт 19.11 (0 год)\nВідключень за графіком немає",
        "Чт 19.11 (4 год)\n• 20:00–24:00",
    ]


def test_compact_daily_preserves_uncertainty_and_queue():
    day = datetime(2026, 11, 23).date()
    spans = [(60,120,"off"), (180,240,"maybe")]
    text = bot.compact_daily_message(day, spans, group="GPV3.1")
    assert text == "Пн 23.11 (2 год) · Черга 3.1\nВідключення:\n• 01:00–02:00\nМожливі відключення:\n• 03:00–04:00"
    assert bot.compact_daily_message(day, spans, conditional=True) == (
        "Пн 23.11 (2 год)\nМожливі відключення:\n• 01:00–02:00\n• 03:00–04:00")


@pytest.mark.parametrize("kind", ["week", "week_cancel"])
def test_disabled_weekly_delivery_preserves_checkpoint(kind, tmp_path, monkeypatch):
    path, _, sent = _late_test_setup(tmp_path, monkeypatch, {"1":"yes","2":"yes","3":"yes"})
    key = "week:2026-11-16:GPV3.1"
    old = {"status":"outages","digest":"previous"}
    seed_state(path, {key:old})
    monkeypatch.setattr(bot, "collect_notifications",
                        lambda *_: [(key, ("changed",), kind, ())])
    asyncio.run(bot.once())
    assert sent == []
    assert bot.state_read(path)[key] == old


def test_two_installations_route_only_to_their_own_chat(tmp_path, monkeypatch):
    import alerts
    deliveries = []
    for n in (1, 2):
        path = tmp_path / f"state-{n}.json"
        setup(monkeypatch, path)
        group = f"Zone:{n}"
        city = f"Тестоград {n}"
        token, chat = f"test-token-{n}", f"-10000{n}"
        config = dict(TEST_CONFIG, operator=f"Оператор {n}",
                      city_label=city, city_forms=[city],
                      region_label=f"Область {n}", region_forms=[f"Область {n}"],
                      site_url=f"https://utility{n}.invalid/schedule",
                      ajax_url=f"https://utility{n}.invalid/ajax",
                      queue_catalog=[group], queue_display_prefix="",
                      state_key=hashlib.sha256(token.encode()).hexdigest(),
                      address=dict(TEST_CONFIG["address"], city=city, house=f"{n}А/1"))
        config.pop("telegram_feed")
        monkeypatch.setenv("POWER_CONFIG_JSON", json.dumps(config))
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
        monkeypatch.setenv("TELEGRAM_CHAT_ID", chat)

        async def home(raw):
            assert json.loads(raw)["city"] == city
            assert json.loads(raw)["house"] == f"{n}А/1"
            return address_entry([group])

        async def schedule(groups):
            assert list(groups) == [group]
            return fake_schedule(group, days=1)

        monkeypatch.setattr(alerts, "fetch_address_status", home)
        monkeypatch.setattr(bot, "get_schedule", schedule)
        monkeypatch.setattr(bot, "telegram_send",
                            lambda token, chat, msg, deadline=None, **kwargs: deliveries.append((token, chat)))
        asyncio.run(bot.once())
        asyncio.run(bot.once())
    assert deliveries == [("test-token-1","-100001"), ("test-token-2","-100002")]


@pytest.mark.parametrize("hour,minute,old_start,new_start,end", [
    (5, 21, 240, "04:20", 480), (16, 36, 870, "14:45", 1110),
])
def test_address_update_with_only_a_past_start_change(hour, minute, old_start, new_start, end):
    now = datetime(2026, 11, 23, hour, minute, tzinfo=KYIV)
    published = {"2026-11-23:Q": {"status": "outages", "spans": [(old_start, end, "off")]}}
    report = {"status": "active", "start": new_start + " 23.11.2026",
              "end": bot.clock(end) + " 23.11.2026"}
    assert not bot.address_already_announced(report, None, published, ["Q"], now, False)
    assert not bot.address_already_announced(report, None, {}, ["Q"], now, False)
    assert not bot.address_already_announced(report, None, published, ["Q", "Q2"], now, False)
    assert not bot.address_already_announced(report, None, published, ["Q"], now, True)


@pytest.mark.parametrize("schedule_first", [True, False])
def test_address_and_schedule_share_only_equivalent_visible_intervals(tmp_path, monkeypatch, schedule_first):
    import alerts
    path, current, sent = _late_test_setup(tmp_path, monkeypatch, {"1":"yes","2":"yes","3":"yes"})
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    entry = address_entry(["GPV3.1"])

    async def home(_secret):
        return entry

    monkeypatch.setattr(alerts, "fetch_address_status", home)
    if schedule_first:
        current["source"]["3"] = "no"
        asyncio.run(bot.once())
    entry.start_date = "19.11.2026 20:15"
    entry.end_date = "20.11.2026 00:00"
    asyncio.run(bot.once())
    current["source"]["3"] = "no"
    asyncio.run(bot.once())
    assert len(sent) == 2
    plan = "Чт 19.11 (4 год)\n• 20:00–24:00"
    assert sent[-1] == plan + "\n• 20:15–24:00 (окреме повідомлення)"
    entry.start_date = "19.11.2026 20:22"
    asyncio.run(bot.once())
    assert sent[-1] == plan + "\n• 20:22–24:00 (окреме повідомлення)"
    entry.end_date = "19.11.2026 23:30"
    asyncio.run(bot.once())
    assert sent[-1] == plan + "\n• 20:22–23:30 (окреме повідомлення)"
    assert len(sent) == 4


def test_status_changes_without_slot_changes_update_delivered_message(tmp_path, monkeypatch):
    path, _, sent = _late_test_setup(tmp_path, monkeypatch, {"1":"yes","2":"yes","3":"no"})
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    asyncio.run(bot.once())
    for status in ("active", "closed"):
        state = bot.state_read(path)
        state["official:status:emergency:region"] = {"status": status}
        bot.state_write(path, state)
        asyncio.run(bot.once())
        asyncio.run(bot.once())
    assert [msg.splitlines()[1] for msg in sent] == [
        "• 20:00–24:00", "• Можливе відключення 20:00–24:00", "• 20:00–24:00"]


def test_retired_queue_in_checkpoint_cannot_block_new_assignment():
    from house_reliability import house_queue_transition
    old = "Q" + "a" * 24
    queues, message = house_queue_transition({"house:groups": [old]}, ("GPV3.1",))
    assert queues == ["GPV3.1"]
    assert "Попередній код не розпізнано" in message and old not in message
    assert house_queue_transition({"house:groups": queues}, tuple(queues))[1] is None


def test_reversed_address_interval_does_not_replace_active_notice():
    from alerts import address_decision
    entry = address_entry(["GPV3.1"])
    entry.start_date = "23.11.2026 18:00"
    entry.end_date = "23.11.2026 16:00"
    state = {"address:last_outage": {"status": "active", "end": "23.11.2026 19:00"}}
    with pytest.raises(ValueError, match="Invalid address outage interval"):
        address_decision(entry, state, datetime(2026,11,23,17,tzinfo=KYIV))
    assert state["address:last_outage"]["status"] == "active"


def test_schedule_cancellation_keeps_confirmed_address_outage_visible(tmp_path, monkeypatch):
    import alerts
    _, current, sent = _late_test_setup(tmp_path, monkeypatch, {"1":"yes","2":"yes","3":"no"})
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    entry = address_entry(["GPV3.1"])
    entry.start_date = "19.11.2026 20:10"
    entry.end_date = "19.11.2026 23:30"

    async def home(_secret):
        return entry

    monkeypatch.setattr(alerts, "fetch_address_status", home)
    asyncio.run(bot.once())
    current["source"]["3"] = "yes"
    asyncio.run(bot.once())
    assert sent == ["Чт 19.11 (4 год)\n• 20:00–24:00\n• 20:10–23:30 (окреме повідомлення)",
                    "Чт 19.11 (3 год 20 хв)\n• 20:10–23:30 (окреме повідомлення)"]



def test_later_address_correction_preserves_evening_outage(tmp_path, monkeypatch):
    import alerts
    _, current, sent = _late_test_setup(tmp_path, monkeypatch, {})
    now = datetime(2026, 11, 24, 14, 36, tzinfo=KYIV)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(bot, "datetime", Clock)
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    group = "GPV3.1"
    stamp = str(int(now.timestamp()))
    slots = {"1": "yes", "2": "no", "3": "yes", "4": "no"}
    labels = {"1":"00:00–11:30", "2":"11:30–18:30", "3":"18:30–22:00", "4":"22:00–24:00"}
    source, _ = _late_schedule(current["source"])
    source.fact.days = {stamp: {group: slots}}
    source.preset.time_zone = labels
    entry = address_entry([group])
    entry.start_date = "24.11.2026 12:05"
    entry.end_date = "24.11.2026 15:30"

    async def home(_secret):
        return entry

    async def schedule(_groups):
        return source, [group]

    monkeypatch.setattr(alerts, "fetch_address_status", home)
    monkeypatch.setattr(bot, "get_schedule", schedule)
    slots["2"] = "yes"
    asyncio.run(bot.once())
    slots["2"] = "no"
    asyncio.run(bot.once())
    assert sent == ["Вт 24.11 (5 год 25 хв)\n• 12:05–15:30 (окреме повідомлення)\n• 22:00–24:00",
                    "Вт 24.11 (9 год)\n• 11:30–18:30\n• 12:05–15:30 (окреме повідомлення)\n• 22:00–24:00"]
    count = len(sent)
    entry.end_date = "24.11.2026 18:30"
    asyncio.run(bot.once())
    assert len(sent) == count + 1
    assert "12:05–18:30" in sent[-1]
    entry.end_date = "24.11.2026 19:00"
    asyncio.run(bot.once())
    assert len(sent) == count + 2
    assert "12:05–19:00" in sent[-1] and "22:00–24:00" in sent[-1]


def test_official_confirmation_for_new_address_queue(monkeypatch):
    import asyncio
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import bot
    import provider_transport
    from power_config import confirmed_catalog

    now = datetime(2030, 1, 2, tzinfo=bot.KYIV)
    stamp = str(int(now.timestamp()))
    queue = "GPV8.2"
    labels = {"a": "00-12", "b": "12-24"}
    source = SimpleNamespace(preset=SimpleNamespace(time_zone=labels, groups={}),
                             fact=SimpleNamespace(days={stamp: {queue: {"a": "yes", "b": "no"}}}))
    monkeypatch.setattr(provider_transport, "get_schedule", AsyncMock(return_value=source))

    async def check():
        groups, used = await bot.confirm_address_groups([queue], now)
        assert groups == (queue,) and used is source
        assert queue in bot._queue_tokens()
        assert bot.queue_label(queue) == queue

    asyncio.run(check())
    assert confirmed_catalog.get() == ()
    for rows in ({}, {queue: {"a": "yes"}}, {queue: {"a": "yes", "b": "unknown"}}):
        source.fact.days = {stamp: rows}
        with pytest.raises(ValueError):
            asyncio.run(check())
    source.fact.days = {stamp: {queue: {"a": "yes", "b": "no"}}}
    labels["a"] = "01-12"
    with pytest.raises(RuntimeError):
        asyncio.run(check())

def test_dynamic_queue_backup_after_restart(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    import provider_transport

    path = tmp_path / "state.json"
    setup(monkeypatch, path)
    address = setup_address(monkeypatch)
    queue = "GPV8.2"
    address["queues"] = [queue]
    source, _ = fake_schedule(queue, days=1)
    source.preset.time_zone["1"] = "00-12"
    read_table = AsyncMock(return_value=source)
    monkeypatch.setattr(provider_transport, "get_schedule", read_table)
    sent = []
    monkeypatch.setattr(bot, "telegram_send", lambda *args, **kwargs: sent.append(args[2]))
    asyncio.run(bot.once())
    assert queue not in path.read_text()
    assert bot.state_read(path)["house:queue_backup"]
    assert read_table.await_count == 1
    sent.clear()
    address["queues"] = []
    with pytest.raises(RuntimeError, match="address_lookup"):
        asyncio.run(bot.once())
    assert read_table.await_count == 2 and not sent
    state = bot.state_read(path)
    state["house:last_verified_at"] = (datetime.now(KYIV) - timedelta(days=2)).isoformat()
    bot.state_write(path, state)
    with pytest.raises(RuntimeError, match="address_lookup"):
        asyncio.run(bot.once())
    assert read_table.await_count == 2 and not sent


@pytest.mark.parametrize("address_revision", [False, True])
def test_combined_active_start_revisions_update_pin_and_notify_once(tmp_path, monkeypatch, address_revision):
    import alerts
    import schedule_board
    path, current, sent = _late_test_setup(tmp_path, monkeypatch, {"1":"yes", "2":"yes", "3":"no"})
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    monkeypatch.setenv("WEEKLY_SCHEDULE_MODE", "combined")
    monkeypatch.setenv("TELEGRAM_SCHEDULE_BOARD", "true")
    monkeypatch.setenv("NOW_COMMAND_ENABLED", "false")
    entry = address_entry(["GPV3.1"])
    async def home(_):
        return entry
    monkeypatch.setattr(alerts, "fetch_address_status", home)
    pins = []
    monkeypatch.setattr(schedule_board, "update_pin", lambda state, text, *args: pins.append(text))

    def run():
        asyncio.run(bot.once())

    run()
    assert sent == [pins[-1]]
    sent.clear()
    assert "20:00–24:00" in pins[-1]
    # Simulate an installed checkpoint that only has the rendered board.
    state = bot.state_read(path)
    state.pop("2026-11-19:GPV3.1:view")
    state["board:cache"] = {"groups": ["GPV3.1"], "records": {
        "2026-11-19": {"GPV3.1": pins[-1]}}}
    bot.state_write(path, state)
    if address_revision:
        entry.start_date = "19.11.2026 20:15"
        entry.end_date = "20.11.2026 00:00"
        expected = "20:15"
    else:
        current["source"]["2"] = "no"
        expected = "12:00"
    run()
    assert len(sent) == 1
    assert expected in pins[-1] and expected in sent[-1]
    assert ("20:00–24:00" in pins[-1]) == address_revision
    if address_revision:
        entry.start_date = "19.11.2026 20:22"
        current["source"]["2"] = "no"
        expected = "20:22"
    else:
        current["source"]["2"] = "yes"
        expected = "20:00"
    run()
    run()
    assert len(sent) == 2
    assert expected in pins[-1] and expected in sent[-1]
    current["source"]["1"] = "no"
    run()
    assert len(sent) == 2


def test_combined_sends_both_full_days_once(tmp_path, monkeypatch):
    slots = {"1": "no", "2": "yes", "3": "no"}
    _, _, sent = _late_test_setup(tmp_path, monkeypatch, slots)
    monkeypatch.setenv("WEEKLY_SCHEDULE_MODE", "combined")
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)

    async def load(*_groups):
        source, groups = _late_schedule(slots)
        stamp, rows = next(iter(source.fact.days.items()))
        tomorrow = datetime.fromtimestamp(int(stamp), KYIV) + timedelta(days=1)
        source.fact.days[str(int(tomorrow.timestamp()))] = rows
        return source, groups

    monkeypatch.setattr(bot, "get_schedule", load)
    asyncio.run(bot.once())
    asyncio.run(bot.once())
    assert sent == [
        "Чт 19.11 (16 год)\n• 00:00–12:00\n• 20:00–24:00",
        "Пт 20.11 (16 год)\n• 00:00–12:00\n• 20:00–24:00",
    ]


@pytest.mark.parametrize("revision,offset,expected", [
    ("same", -8, 15), ("same", 0, 15), ("same", 30, 15), ("same", 31, 14),
    ("same", 89, 14), ("same", 90, 14), ("same", 300, 10), ("same", 929, 1), ("same", 930, None), ("cancel", -8, None), ("move", -8, None),
    ("incomplete", -8, None), ("emergency", -8, None),
])
def test_prepared_reminder_rechecks_live_state(tmp_path, monkeypatch, revision, offset, expected):
    import schedule_board
    path, current, _ = _late_test_setup(tmp_path, monkeypatch, {"1":"yes", "2":"yes", "3":"no"})
    target = datetime(2026, 11, 19, 19, 44, 30, tzinfo=KYIV)
    clock = [target - timedelta(minutes=3, seconds=40)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz or KYIV)

    async def advance(seconds):
        clock[0] += timedelta(seconds=seconds)

    monkeypatch.setattr(bot, "datetime", Clock)
    monkeypatch.setattr(bot.time, "time", lambda: clock[0].timestamp())
    monkeypatch.setattr(asyncio, "sleep", advance)
    monkeypatch.setenv("TIMED_GROUP_REMINDER", "true")
    monkeypatch.setenv("REMINDER_MINUTES", "20")
    monkeypatch.setenv("TELEGRAM_SCHEDULE_BOARD", "true")
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    pins = []
    monkeypatch.setattr(schedule_board, "update_pin", lambda *a: pins.append(clock[0]))
    messages = []
    def post(_url, data, timeout):
        messages.append((clock[0], data["text"]))
        return SimpleNamespace(status_code=200, json=lambda: {"ok":True, "result":{"message_id":7}})
    monkeypatch.setattr(bot, "telegram_send", telegram_send_for_test)
    monkeypatch.setattr(bot.requests, "post", post)
    asyncio.run(bot.once())
    assert pins and messages and path.exists()
    assert all("⏰" not in body for _, body in messages)
    assert f"reminder_at={int(target.timestamp())}" in output.read_text()
    monkeypatch.setenv("CONFIRM_REMINDER_AT", str(int(target.timestamp())))
    clock[0] = target + timedelta(seconds=offset)
    if revision == "cancel":
        current["source"]["3"] = "yes"
    if revision == "move":
        current["source"].update({"2":"no","3":"yes"})
    if revision == "incomplete":
        del current["source"]["3"]
    if revision == "emergency":
        state = bot.state_read(path)
        state["official:status:emergency:test"] = {"status":"active"}
        bot.state_write(path, state)
    for _ in range(2):
        if revision == "incomplete":
            with pytest.raises(RuntimeError, match="invalid_daily_fact"):
                asyncio.run(bot.once())
        else:
            asyncio.run(bot.once())
    reminders = [(when, body) for when, body in messages if "⏰" in body]
    if expected is None:
        assert not reminders
    else:
        assert reminders == [(max(target, target + timedelta(seconds=offset)),
                              f"⏰ до відключення ≈ {expected} хв.")]


def test_wait_respects_job_budget_and_expiry(monkeypatch):
    waits = []
    monkeypatch.setattr(bot.time, "time", lambda: 1000)
    monkeypatch.setattr(bot.time, "sleep", waits.append)
    assert bot.wait_for_reminder(1200, 950)
    assert waits == [188]
    assert not bot.wait_for_reminder(1200, 800)
    assert bot.wait_for_reminder(910, 950)
    assert not bot.wait_for_reminder(70, 950)
    assert waits == [188, 0]


def test_reminder_retry_recalculates_remaining_minutes(monkeypatch, caplog):
    target = datetime(2026, 11, 19, 19, 45, tzinfo=KYIV)
    clock = [target]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    monkeypatch.setattr(bot, "datetime", Clock)
    monkeypatch.setattr(bot.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + timedelta(seconds=s)))
    messages = []
    def post(_url, data, timeout):
        messages.append(data["text"])
        if len(messages) == 1:
            return SimpleNamespace(status_code=429, json=lambda: {"parameters":{"retry_after":2}})
        return SimpleNamespace(status_code=200, json=lambda: {"ok":True, "result":{
            "message_id":3, "date":int(clock[0].timestamp())}})
    monkeypatch.setattr(bot.requests, "post", post)
    with caplog.at_level("INFO"):
        assert bot.telegram_send("test", "test", "prepared", deadline=target + timedelta(minutes=1),
                                 reminder_start=target + timedelta(minutes=15)) == 3
    assert messages == ["⏰ до відключення ≈ 15 хв.", "⏰ до відключення ≈ 14 хв."]
    assert "898 seconds before outage" in caplog.text
