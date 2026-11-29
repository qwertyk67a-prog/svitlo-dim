import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
import bot
import schedule_board
from test_house_reliability import KYIV, _late_schedule, setup

NOW = datetime(2026, 11, 19, 14, tzinfo=KYIV)
TODAY = "2026-11-19"
TOMORROW = "2026-11-20"


@pytest.mark.parametrize("before,after,expected", [
    ([], [(780, 900)], True),
    ([(780, 900)], [(720, 900)], False),
    ([(780, 900)], [(720, 960)], True),
    ([(780, 900)], [(780, 800)], True),
    ([(900, 960)], [], True),
    ([(300, 420)], [(300, 480)], False),
    ([(300, 420), (900, 960)], [(300, 480), (930, 960)], True),
])
def test_remaining_today(before, after, expected):
    def record(spans):
        return {"spans": [(a, b, "off") for a, b in spans]}
    assert bot.sound_for_change("schedule", TODAY + ":Q", record(before), record(after), NOW) == expected
    assert not bot.sound_for_change("schedule", TOMORROW + ":Q", record(before), record(after), NOW)


@pytest.mark.parametrize("origin,key", [("schedule", "week:2026-11-16:Q"), ("resident_plan", "board:daily")])
def test_multi_day_sound(origin, key):
    def record(today_end, tomorrow_end):
        return {"days": {TODAY: [[720, today_end]], TOMORROW: [[720, tomorrow_end]]}}
    old = record(900, 900)
    assert not bot.sound_for_change(origin, key, old, record(900, 950), NOW)
    assert bot.sound_for_change(origin, key, old, record(930, 950), NOW)


def test_address_remaining_today():
    def record(start, end):
        return {"status": "active", "start": start, "end": end}
    old = record("19.11.2026 12:00", "19.11.2026 15:00")
    def sound(new):
        return bot.sound_for_change("address", "address:last_outage", old, new, NOW)
    assert not sound(record("19.11.2026 11:00", "19.11.2026 15:00"))
    assert sound(record("19.11.2026 11:00", "19.11.2026 16:00"))
    assert sound({"status": "expired"})


@pytest.mark.parametrize("night", [False, True])
def test_group_telegram_flags(tmp_path, monkeypatch, night):
    setup(monkeypatch, tmp_path / "state.json")
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    monkeypatch.setenv("WEEKLY_SCHEDULE_MODE", "combined")
    monkeypatch.setenv("TELEGRAM_SCHEDULE_BOARD", "true")
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz or KYIV)
    monkeypatch.setattr(bot, "datetime", Clock)
    monkeypatch.setattr(schedule_board, "quiet", lambda _: night)
    slots = {"1": "yes", "2": "no", "3": "yes"}
    source, groups = _late_schedule(slots)
    second_date = datetime(2026, 11, 20, tzinfo=KYIV)
    source.fact.days[str(int(second_date.timestamp()))] = {groups[0]: slots.copy()}
    async def load(*args):
        return source, groups
    monkeypatch.setattr(bot, "get_schedule", load)
    monkeypatch.setattr(bot.time, "sleep", lambda _: None)
    calls = []
    def post(url, data, timeout):
        calls.append((data["text"], data["disable_notification"]))
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True, "result": {"message_id": 10}})
    monkeypatch.setattr(bot.requests, "post", post)
    pins = []
    def api(token, method, **params):
        if method == "getChat":
            return {"pinned_message": {"message_id": 12}} if pins else {}
        pins.append((method, params.get("disable_notification")))
        return {"message_id": 12}
    monkeypatch.setattr(schedule_board, "api", api)
    asyncio.run(bot.once())
    assert [sound for _, sound in calls] == [str(night).lower(), "true"]
    assert pins == [("sendMessage", True), ("pinChatMessage", True)]
    calls.clear()
    slots["1"] = "no"
    asyncio.run(bot.once())
    assert [sound for _, sound in calls] == ["true"]
    assert pins[-1] == ("editMessageText", None)
    calls.clear()
    slots["1"] = "yes"
    slots["3"] = "no"
    asyncio.run(bot.once())
    assert [silent for _, silent in calls] == [str(night).lower(), "true"]
    assert "Уточнено час початку" in calls[1][0]
    calls.clear()
    asyncio.run(bot.once())
    assert not calls
