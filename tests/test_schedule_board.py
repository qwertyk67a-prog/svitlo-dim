from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import schedule_board
from schedule_board import KYIV, answer_commands, quiet, update_pin, build_board
from types import SimpleNamespace
from bot import parse_verified, compact_daily_message


def test_kyiv_silent_boundaries(monkeypatch):
    from astral import Observer

    monkeypatch.setattr(schedule_board, "city_observer", lambda: Observer(48, 33))
    schedule_board.city_sunset.cache_clear()
    winter = datetime(2026, 11, 27, 10, tzinfo=KYIV)
    summer = datetime(2026, 6, 21, 20, tzinfo=KYIV)
    end = schedule_board.city_sunset(winter.date())
    tick = timedelta(microseconds=1)
    assert quiet(winter - tick) and not quiet(winter)
    assert not quiet(end - tick) and quiet(end.astimezone(timezone.utc))
    assert not quiet(summer - tick) and quiet(summer)
    schedule_board.city_sunset.cache_clear()


def test_pin_is_silent_during_day_and_night():
    for silent in (True, False):
        with patch("schedule_board.quiet", return_value=silent):
            calls = []
            def call(method, **args):
                calls.append((method, args))
                return {}
            update_pin({}, "text", "chat", call, lambda *_: 7, lambda: None)
            assert calls[-1] == ("pinChatMessage", dict(chat_id="chat", message_id=7,
                                                        disable_notification=True))


def test_board_only_edits_its_own_card_after_migration():
    state = {"board:owner": "12"}
    calls = []
    top = {"message_id": 10, "from":{"id":12}, "text":"23.11.2026\nВідключення:\n10:00–12:00"}
    def call(method, **args):
        if method == "getChat":
            return {"pinned_message":top}
        calls.append((method,args["message_id"]))
        if method == "pinChatMessage":
            top["message_id"] = args["message_id"]
        elif method == "editMessageText":
            top["text"] = args["text"]
        return True
    def send(chat,text):
        calls.append(("send", 11))
        top["text"] = text
        return 11
    for text in ("first","first","updated"):
        update_pin(state,text,"123",call,send,lambda:None)
    assert calls == [("send",11),("pinChatMessage",11),("unpinChatMessage",10),("editMessageText",11)]


def test_now_enforces_membership_and_saves_offset():
    state = {}
    sent = []
    def call(method, **args):
        if method == "getChatMember":
            return {"status":"member" if args["user_id"] == 2 else "left"}
        if method == "getMe":
            return {"username":"Example_bot"}
        rows = [(-1,"group","/now"),(2,"private","/now@Example_bot"),(3,"private","/now"),
                (-4,"group","/now"),(-1,"group","/now@Other_bot")]
        return [{"update_id":i,"message":{"text":cmd,"chat":{"id":n,"type":k}}}
                for i,(n,k,cmd) in enumerate(rows,1) if i >= args["offset"]]
    for _ in range(2):
        answer_commands(state,"saved","-1",call,lambda n,t:sent.append(n),lambda:None)
    assert sent == [-1,2]
    assert state["board:offset"] == 6


def test_invalid_table_keeps_cache_and_rollover_removes_yesterday():
    now = datetime(2026,11,23,16,0,tzinfo=KYIV)
    stamp = str(int(now.timestamp()))
    source = SimpleNamespace(fact=SimpleNamespace(days={stamp:{"q":{"1":"no","2":"yes"}}}),
                             preset=SimpleNamespace(time_zone={"1":"00-12","2":"12-24"}))
    cache = {}
    def render(day):
        return build_board(cache,source,["q"],day,False,None,True,parse_verified,compact_daily_message)
    assert render(now) == "Пн 23.11 (12 год)\n• 00:00–12:00"
    source.fact.days[stamp]["q"] = {"1":"yes"}
    assert render(now) == "Пн 23.11 (12 год)\n• 00:00–12:00"
    assert "00:00–12:00" not in render(now.replace(day=24))


def test_combined_week_respects_facts_stale_forecast_and_sunday_boundary():
    now = datetime(2026, 11, 25, 12, tzinfo=KYIV)
    slots = {"1": "no", "2": "yes"}
    forecast = SimpleNamespace(get_day=lambda weekday: SimpleNamespace(slots=slots))
    preset = SimpleNamespace(is_active=True, time_zone={"1":"00-12","2":"12-24"}, groups={"q": forecast})
    source = SimpleNamespace(preset=preset, fact=SimpleNamespace(days={
        str(int(now.timestamp())): {"q": {"1":"yes","2":"no"}}
    }))
    cache = {}
    def render(source, week=True):
        return build_board(cache, source, ["q"], now, False, None, True,
                           parse_verified, compact_daily_message, include_week=week)
    text = render(source)
    assert text.count("Ср 25.11") == 1
    assert "Ср 25.11 (12 год)\n• 12:00–24:00" in text
    assert "\n\nЧт 26.11 (12 год)\n• 00:00–12:00\n(тижневий прогноз)\n\nПт 27.11" in text
    assert "Тижневий" not in text
    assert "Пн 30.11" not in text
    assert "Вт 01.12" not in text
    assert "останні збережені дані" in render(None)
    assert "Тижневий" not in render(source, False)


def test_combined_board_omits_empty_weekend_and_address_footer():
    now = datetime(2026, 11, 27, 20, tzinfo=KYIV)
    labels = {"1": "00-10", "2": "10:00-16:30", "3": "16:30-19:00",
              "4": "19:00-22:30", "5": "22:30-24:00"}
    clear = dict.fromkeys(labels, "yes")
    friday = dict(clear, **{"2": "no", "4": "no"})
    forecast = SimpleNamespace(get_day=lambda weekday: SimpleNamespace(slots=clear))
    preset = SimpleNamespace(is_active=True, time_zone=labels, groups={"q": forecast})
    source = SimpleNamespace(preset=preset, fact=SimpleNamespace(days={
        str(int(now.timestamp())): {"q": friday}}))
    address = SimpleNamespace(start_date="27.11.2026 19:30", end_date="27.11.2026 23:27")
    cache = {}
    def render():
        return build_board(cache, source, ["q"], now, False, address, True,
                           parse_verified, compact_daily_message, include_week=True)
    expected = "Пт 27.11 (10 год)\n• 10:00–16:30\n• 19:00–22:30"
    assert render() == expected.replace("(10 год)", "(10 год 57 хв)") + "\n• 19:30–23:27 (окреме повідомлення)"
    address.end_date = "27.11.2026 23:45"
    assert render() == expected.replace("(10 год)", "(11 год 15 хв)") + "\n• 19:30–23:45 (окреме повідомлення)"


@pytest.mark.parametrize("number, intervals, header", [
    (16, ["00:00–00:30", "04:00–11:00", "14:30–21:30"], "Пн 16.11 (14 год 30 хв)"),
    (17, ["01:00–08:00", "11:30–18:30", "22:00–24:00"], "Вт 17.11 (16 год)"),
    (18, ["00:00–05:00", "08:30–15:30", "19:00–24:00"], "Ср 18.11 (17 год)"),
    (19, ["00:00–02:00", "05:30–12:30", "16:00–23:00"], "Чт 19.11 (16 год)"),
    (20, ["02:30–09:30", "13:00–20:00", "23:30–24:00"], "Пт 20.11 (14 год 30 хв)"),
    (21, ["00:00–06:30", "10:00–17:00", "20:30–24:00"], "Сб 21.11 (17 год)"),
    (22, ["00:00–03:30", "07:00–14:00", "17:30–24:00"], "Нд 22.11 (17 год)"),
])
def test_daily_total_in_notice_and_pin(number, intervals, header):
    from bot import time_range
    now = datetime(2026, 11, number, 12, tzinfo=KYIV)
    labels = {str(i): value for i, value in enumerate(intervals)}
    slots = dict.fromkeys(labels, "no")
    source = SimpleNamespace(fact=SimpleNamespace(days={str(int(now.timestamp())): {"q": slots}}),
                             preset=SimpleNamespace(time_zone=labels))
    expected = "\n".join([header, *["• " + value for value in intervals]])
    spans = [(*time_range(value), "off") for value in intervals]
    assert compact_daily_message(now.date(), spans) == expected
    assert build_board({}, source, ["q"], now, False, None, True,
                       parse_verified, compact_daily_message) == expected

@pytest.mark.parametrize("start,end,extra", [
    ("11:50", "16:09", True), ("16:19", "18:30", True),
    ("16:00", "22:30", False), ("16:19", "22:30", True),
    ("16:00", "18:30", True),
])
def test_daily_notice_and_board_keep_plan_separate(start, end, extra):
    from bot import address_notice_with_schedule
    now = datetime(2026, 11, 30, 16, 41, tzinfo=KYIV)
    labels = {"1": "00:00–01:30", "2": "07:00–10:30", "3": "16:00–22:30"}
    source = SimpleNamespace(fact=SimpleNamespace(days={
        str(int(now.timestamp())): {"q": dict.fromkeys(labels, "no")}}),
        preset=SimpleNamespace(time_zone=labels, groups={}, is_active=False))
    address = SimpleNamespace(start_date="30.11.2026 " + start, end_date="30.11.2026 " + end)
    record = {"start": address.start_date, "end": address.end_date, "status": "active"}
    expected = "Пн 30.11 (11 год 30 хв)\n• 00:00–01:30\n• 07:00–10:30\n• 16:00–22:30"
    if extra:
        lines = expected.splitlines()
        if start == "11:50":
            lines[0] = "Пн 30.11 (15 год 40 хв)"
        lines.insert(3 if start == "11:50" else 4, f"• {start}–{end} (окреме повідомлення)")
        expected = "\n".join(lines)
    observed = now.replace(hour=12, minute=41) if start == "11:50" else now
    assert address_notice_with_schedule(record, observed, source, ["q"], False) == expected
    assert build_board({}, source, ["q"], observed, False, address, True,
                       parse_verified, compact_daily_message, include_week=True) == expected


def test_pin_and_notice_share_saved_plan_when_daily_table_disappears():
    from bot import address_notice_with_schedule
    now = datetime(2026, 12, 1, 16, 24, tzinfo=KYIV)
    forecast = SimpleNamespace(get_day=lambda _: SimpleNamespace(slots={"1": "no"}))
    preset = SimpleNamespace(is_active=True, time_zone={"1": "00-24"}, groups={"q": forecast})
    source = SimpleNamespace(preset=preset, fact=SimpleNamespace(days={}))
    addr = SimpleNamespace(start_date="01.12.2026 10:22", end_date="01.12.2026 16:30")
    record = {"status": "active", "start": addr.start_date, "end": addr.end_date}
    for state in ({}, {"2026-12-01:q": {"spans": [[60, 270, "off"], [600, 990, "off"], [1140, 1350, "off"]]}}):
        board = build_board({}, source, ["q"], now, False, addr, True, parse_verified,
                            compact_daily_message, include_week=True, history=state)
        notice = address_notice_with_schedule(record, now, source, ["q"], False, state)
        assert board.count("Вт 01.12") == 1
        assert board.split("\n\n")[0] == notice
        assert "недоступний" not in board
        assert ("19:00–22:30" in notice) == bool(state)


def test_empty_daily_table_address_notice_board_and_now_agree():
    from bot import address_notice_with_schedule
    now = datetime(2026, 12, 26, 21, 36, tzinfo=KYIV)
    labels = {"1": "00-24"}
    source = SimpleNamespace(
        preset=SimpleNamespace(time_zone=labels, groups={}, is_active=False),
        fact=SimpleNamespace(days={
            str(int(now.timestamp())): {"q": {"1": "yes"}},
            str(int((now + timedelta(days=1)).timestamp())): {"q": {"1": "yes"}},
        }),
    )
    address = SimpleNamespace(start_date="26.12.2026 20:56", end_date="27.12.2026 00:56")
    record = {"status": "active", "start": address.start_date, "end": address.end_date}
    expected = ("Сб 26.12 (3 год 4 хв)\n• 20:56–24:00 (окреме повідомлення)\n\n"
                "Нд 27.12 (0 год 56 хв)\n• 00:00–00:56 (окреме повідомлення)")
    assert address_notice_with_schedule(record, now, source, ["q"], False) == expected
    board = build_board({}, source, ["q"], now, False, address, True,
                        parse_verified, compact_daily_message, include_week=True)
    assert board == expected
    sent = []
    def call(method, **kwargs):
        assert method == "getUpdates"
        return [{"update_id": 1, "message": {"text": "/now", "chat": {"id": -1}}}]
    answer_commands({}, board, "-1", call, lambda chat, text: sent.append(text), lambda: None)
    assert sent == [expected]
