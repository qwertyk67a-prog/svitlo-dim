"""Only one destination; alert delivery must remain timely or be suppressed."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from unittest.mock import Mock
import pytest

from bot import parse_verified, telegram_send
from house_reliability import (
    parse_reminder_minutes, due_reminders, house_queue_transition,
    verified_house_queues, trim_state,
)

KYIV = ZoneInfo("Europe/Kyiv")
DAY = date(2026, 11, 12)
GROUP = "GPV3.1"
LABELS = {"1": "17-18", "2": "18-19", "3": "19-20"}


def provider(day=DAY, active=True, possible=False, missing=False):
    dt = datetime(day.year, day.month, day.day, tzinfo=KYIV)
    slots = {"1": "yes", "2": ("maybe" if possible else "no") if active else "yes",
             "3": "yes"}
    if missing:
        slots.pop("3")
    fact = SimpleNamespace(days={str(int(dt.timestamp())): {GROUP: slots}})
    preset = SimpleNamespace(time_zone=LABELS)
    return SimpleNamespace(preset=preset, fact=fact)


def on(hour, minute, second=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=KYIV)


def test_opt_in_default_off_and_multiple_choices():
    for value in ("", "0", None, "   "):
        assert parse_reminder_minutes(value) == ()
    assert parse_reminder_minutes("5") == (5,)
    assert parse_reminder_minutes(" 5,15,5,60 ") == (60, 15, 5)
    for value in ("1", "10", "70", "0,5", "five", "5,", "5;15", "-5"):
        with pytest.raises(ValueError):
            parse_reminder_minutes(value)


def test_grace_covers_poll_interval_and_stops_at_outage():
    src = provider()
    assert due_reminders(src, GROUP, on(17,54,59), (5,), {}, parse_verified) == []
    items = due_reminders(src, GROUP, on(17,55,30), (5,), {}, parse_verified)
    assert len(items) == 1
    key, message, deadline = items[0]
    assert key == "reminder:2026-11-12:GPV3.1:1080:5"
    assert message == "⏰ до відключення ≈ 4 хв."
    assert deadline == on(18,0)
    assert len(due_reminders(src, GROUP, on(17,58), (5,), {}, parse_verified)) == 1
    assert due_reminders(src, GROUP, on(17,59), (5,), {}, parse_verified)
    assert due_reminders(src, GROUP, on(17,50,1), (15,), {}, parse_verified)
    assert due_reminders(src, GROUP, on(17,51), (15,), {}, parse_verified) == []
    assert due_reminders(src, GROUP, on(18,0), (5,), {}, parse_verified) == []
    assert due_reminders(src, GROUP, on(18,1), (5,), {}, parse_verified) == []


def test_no_repeat_after_a_successful_notice_and_multiple_leads():
    src = provider()
    earlier = due_reminders(src, GROUP, on(17,45,20), (15,5), {}, parse_verified)
    assert len(earlier) == 1
    state = {earlier[0][0]: {"sent": True}}
    assert due_reminders(src, GROUP, on(17,45,40), (15,5), state, parse_verified) == []
    later = due_reminders(src, GROUP, on(17,55,10), (15,5), state, parse_verified)
    assert len(later) == 1
    assert later[0][0].endswith(":5")


def test_no_reminder_on_missing_possible_or_cancelled_schedule():
    for src in (provider(active=False),provider(possible=True),provider(missing=True)):
        assert due_reminders(src, GROUP, on(17,55), (5,), {}, parse_verified) == []


def test_no_reminder_from_tentative_weekly_forecast():
    src = provider()
    src.fact = None
    assert due_reminders(src, GROUP, on(17,55), (5,), {}, parse_verified) == []


def test_tomorrow_midnight_reminder_can_be_due_today():
    day = DAY + timedelta(days=1)
    s = provider(day=day)
    s.preset.time_zone = {"1":"00-01","2":"01-02","3":"02-03"}
    stamp = next(iter(s.fact.days))
    s.fact.days[stamp][GROUP] = {"1":"no","2":"yes","3":"yes"}
    items = due_reminders(s,GROUP,on(23,55,10),(5,),{},parse_verified)
    assert len(items) == 1
    assert items[0][1] == "⏰ до відключення ≈ 4 хв."


def test_initial_single_verified_queue_is_silent():
    state = {}
    queues, notice = house_queue_transition(state, ("GPV3.1",), GROUP)
    assert queues == ["GPV3.1"]
    assert notice is None


def test_one_verified_queue_is_replaced_automatically():
    state = {"house:groups": ["GPV3.1"]}
    queues, notice = house_queue_transition(state, ("GPV5.1",), GROUP)
    assert queues == ["GPV5.1"]
    assert "Додано: GPV5.1" in notice
    assert "Вилучено: GPV3.1" in notice
    assert "продовжує" in notice
    assert "Вулиця_Приклад" not in notice
    # State must not advance before successful Telegram delivery.
    assert state["house:groups"] == ["GPV3.1"]
    state["house:groups"] = queues
    _, repeated = house_queue_transition(state, ("GPV5.1",), GROUP)
    assert repeated is None


def test_new_queue_added_to_house_without_disabling_old_queue():
    state = {"house:groups": ["GPV3.1"]}
    groups, msg = house_queue_transition(state, ("GPV3.1", "GPV5.1"), GROUP)
    assert groups == ["GPV3.1", "GPV5.1"]
    assert "Додано: GPV5.1" in msg
    assert "Вилучено" not in msg
    assert "Коди в адресному записі: GPV3.1, GPV5.1" in msg


def test_old_queue_removed_but_remaining_queue_stays_active():
    state = {"house:groups": ["GPV3.1", "GPV5.1"]}
    groups, msg = house_queue_transition(state, ("GPV5.1",), GROUP)
    assert groups == ["GPV5.1"]
    assert "Вилучено: GPV3.1" in msg
    assert "Додано:" not in msg


def test_initial_verified_queues_are_baselined_without_false_change():
    groups, msg = house_queue_transition({}, ("GPV4.1", "GPV4.2"), GROUP)
    assert groups == ["GPV4.1", "GPV4.2"]
    assert msg is None


def test_invalid_ambiguous_and_missing_groups_are_not_deletions():
    import pytest
    for value in ([], None, (), ["GPV3.1", "garbage"], ["4.1"]):
        with pytest.raises(ValueError):
            verified_house_queues(value)
    assert verified_house_queues(["GPV3.1", "GPV5.1", "GPV3.1"]) == (
        "GPV3.1", "GPV5.1"
    )


def test_legacy_queue_hold_not_used_for_auto_tracking():
    state = {"house:queue_hold": {
        "code": "secret", "groups": ["GPV5.1"], "notified": True
    }}
    groups, msg = house_queue_transition(state, ("GPV5.1",), GROUP)
    assert groups == ["GPV5.1"]
    assert msg is None  # A queue_hold alone proves no prior queue.
    assert "secret" not in str(msg)



def test_old_state_pruned_without_touching_current_events():
    state = {"2026-10-01:GPV3.1":"old",
             "reminder:2026-10-01:GPV3.1:1080:5":{"sent":True},
             "2026-11-12:GPV3.1":{"digest":"x"},
             "house:queue_hold":{"code":"abc"},
             "official:last_id":4800}
    assert trim_state(state,DAY) == 2
    assert "2026-11-12:GPV3.1" in state
    assert "official:last_id" in state
    assert "house:queue_hold" in state


def test_telegram_429_retry_after_respected(monkeypatch):
    first = Mock(status_code=429)
    first.json.return_value={"ok":False,"parameters":{"retry_after":1}}
    second = Mock(status_code=200)
    second.json.return_value={"ok":True,"result":{"message_id":99}}
    post=Mock(side_effect=[first, second])
    sleep=Mock()
    monkeypatch.setattr("bot.requests.post",post)
    monkeypatch.setattr("bot.time.sleep",sleep)
    assert telegram_send("test-token","-123","<b>Тест</b>") == 99
    assert post.call_count == 2
    sleep.assert_called_once_with(1)


def test_telegram_429_very_long_wait_not_retried(monkeypatch):
    response=Mock(status_code=429)
    response.json.return_value={"parameters":{"retry_after":120}}
    post=Mock(return_value=response)
    monkeypatch.setattr("bot.requests.post",post)
    with pytest.raises(RuntimeError,match="120"):
        telegram_send("private-token","-123","Тест")
    assert post.call_count == 1


def test_reminder_never_sent_after_deadline(monkeypatch):
    post=Mock()
    monkeypatch.setattr("bot.requests.post",post)
    with pytest.raises(RuntimeError,match="минув"):
        telegram_send("private-token","-123","Тест",deadline=on(0,0))
    post.assert_not_called()



def test_cached_queue_timestamp_must_be_recent_and_timezone_aware():
    from house_reliability import cached_queue_is_fresh
    now = on(15, 0)
    assert cached_queue_is_fresh((now - timedelta(hours=23)).isoformat(), now)
    assert not cached_queue_is_fresh((now - timedelta(hours=25)).isoformat(), now)
    assert not cached_queue_is_fresh((now + timedelta(minutes=2)).isoformat(), now)
    assert not cached_queue_is_fresh(now.replace(tzinfo=None).isoformat(), now)
    assert not cached_queue_is_fresh("not-a-date", now)
    assert not cached_queue_is_fresh(None, now)


def test_prune_only_closed_dated_incidents_not_open_emergencies():
    from house_reliability import trim_state
    reference = date(2026, 11, 22)
    old = "2026-10-20T14:00:00+03:00"
    recent = "2026-11-21T14:00:00+02:00"
    state = {
        "official:incident:emergency:region:closed": {
            "status": "ended", "published": old,
        },
        "official:incident:emergency:region:active": {
            "status": "active", "published": old,
        },
        "official:incident:gav:region:recent": {
            "status": "ended", "published": recent,
        },
    }
    assert trim_state(state, reference) == 1
    assert "official:incident:emergency:region:closed" not in state
    assert "official:incident:emergency:region:active" in state
    assert "official:incident:gav:region:recent" in state


@pytest.mark.parametrize(("last_slot", "count"), [("no", 0), ("yes", 1), ("maybe", 1)])
def test_midnight_continuation_requires_confirmed_previous_outage(last_slot, count):
    tomorrow = DAY + timedelta(days=1)
    src = provider(day=tomorrow)
    src.preset.time_zone = {"1": "00-01", "2": "01-23", "3": "23-24"}
    src.fact.days = {
        str(int(on(0, 0, day=tomorrow).timestamp())): {GROUP: {"1": "no", "2": "yes", "3": "yes"}},
        str(int(on(0, 0).timestamp())): {GROUP: {"1": "yes", "2": "yes", "3": last_slot}},
    }
    assert len(due_reminders(src, GROUP, on(23, 44, 30), (20,), {}, parse_verified)) == count
