import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import (
    address_notice_with_schedule, cancellation_message, collect_notifications, day_message, duration,
    compact_daily_message, cached_board_spans, fingerprint, intervals, minutes_text, parse_verified, state_digest,
    newly_current_schedule_outage,
    state_status, time_range, weekly_cancellation_message, weekly_message,
)

KYIV = ZoneInfo("Europe/Kyiv")
TODAY = date(2026, 11, 8)
TOMORROW = TODAY + timedelta(days=1)
GROUP = "GPV3.1"
LABELS = {"1": "00-01", "2": "01-02", "3": "02-03"}
CLEAR = {"1": "yes", "2": "yes", "3": "yes"}


def test_address_notice_shows_date_and_interval_only():
    now = datetime(2026, 11, 27, 19, 51, tzinfo=KYIV)
    record = {"status": "active", "start": "27.11.2026 19:30", "end": "27.11.2026 23:27"}
    message = address_notice_with_schedule(record, now, None, [], False)
    assert message == "Пт 27.11 (3 год 57 хв)\n• 19:30–23:27 (окреме повідомлення)"


def full(**updates):
    value = dict(CLEAR)
    value.update(updates)
    return value


def fake_source(actual=None, weekly=None, active=True):
    facts = {}
    for day, groups in (actual or {}).items():
        stamp = int(datetime(day.year, day.month, day.day, tzinfo=KYIV).timestamp())
        facts[str(stamp)] = groups

    # Empty/missing weekly days can be simulated with explicit None.
    weekly = weekly or {}
    plans = {
        k: full(**v) if v is not None else None
        for k, v in weekly.items()
    }
    plan = SimpleNamespace(get_day=lambda i: (
        SimpleNamespace(slots=plans.get(i, dict(CLEAR)))
        if plans.get(i, dict(CLEAR)) is not None else None
    ))
    preset = SimpleNamespace(time_zone=LABELS, is_active=active,
                             groups={GROUP: plan})
    fact = (SimpleNamespace(days=facts, update="08.11.2026 12:00")
            if facts else None)
    return SimpleNamespace(preset=preset, fact=fact)


def candidates(source, state=None):
    return collect_notifications(source, GROUP, TODAY, state or {})


def posted_state(kind="outages", digest="old-digest"):
    return {f"{TODAY.isoformat()}:{GROUP}": {"digest": digest, "status": kind}}


def test_hourly_and_minute_slots():
    assert time_range("00-01") == (0, 60)
    assert time_range("23-24") == (1380, 1440)
    assert time_range("00:30–01:00") == (30, 60)
    try:
        time_range("23:30–25:00")
    except ValueError:
        pass
    else:
        raise AssertionError("Invalid slot accepted")


def test_provider_slot_parsing_and_lengths():
    spans, unknown = intervals(
        {"1": "first", "2": "second", "3": "maybe"}, LABELS)
    assert spans == [(0, 30, "off"), (90, 120, "off"), (120, 180, "maybe")]
    assert unknown == 0
    assert duration(spans, "off") == 60
    assert duration(spans, "maybe") == 60
    assert minutes_text(30) == "30 хв"
    assert minutes_text(90) == "1 год 30 хв"
    assert minutes_text(120) == "2 год"


def test_missing_or_incomplete_is_never_cancellation():
    s = fake_source()
    assert candidates(s, posted_state()) == []
    s = fake_source(actual={TODAY: {GROUP: {"1": "yes"}}})
    assert candidates(s, posted_state()) == []
    assert parse_verified({"1": "yes"}, LABELS) is None
    s = fake_source(actual={TODAY: {GROUP: full(**{"1": "unknown"})}})
    assert candidates(s, posted_state()) == []


def test_initial_no_outages_is_silent():
    source = fake_source(actual={TODAY: {GROUP: dict(CLEAR)}})
    assert candidates(source) == []
    assert candidates(fake_source()) == []


def test_initial_new_daily_outage_produces_one_event():
    s = fake_source(actual={TODAY: {GROUP: full(**{"2": "no"})}})
    result = candidates(s)
    assert [row[2] for row in result] == ["day"]
    assert result[0][0] == f"{TODAY.isoformat()}:{GROUP}"
    key, payload, _kind, _parts = result[0]
    assert fingerprint(payload) != ""
    assert candidates(s, {key: {"digest": fingerprint(payload),
                                "status": "outages"}}) == result


def test_previously_planned_then_all_white_sends_one_cancellation():
    s = fake_source(actual={TODAY: {GROUP: dict(CLEAR)}})
    state = posted_state()
    event = candidates(s, state)
    assert len(event) == 1 and event[0][2] == "day_cancel"
    key, payload, _, _ = event[0]
    state[key] = {"digest": fingerprint(payload), "status": "cancelled"}
    assert candidates(s, state) == []


def test_legacy_state_works_for_cancellation():
    old = {f"{TODAY.isoformat()}:{GROUP}": "legacy-sha"}
    s = fake_source(actual={TODAY: {GROUP: dict(CLEAR)}})
    assert candidates(s, old)[0][2] == "day_cancel"
    assert state_status("legacy-sha") == "outages"
    assert state_digest({"digest": "abc", "status": "cancelled"}) == "abc"


def test_cancelled_then_outage_returns_as_newly_planned():
    source = fake_source(actual={TODAY: {GROUP: full(**{"2": "no"})}})
    event = candidates(source, posted_state(kind="cancelled"))
    assert event[0][2] == "day"
    text = day_message(TODAY, GROUP, event[0][3][1], event="resumed")
    assert "знову заплановано" in text


def test_changed_time_and_same_time():
    a = fake_source(actual={TODAY: {GROUP: full(**{"1": "no"})}})
    b = fake_source(actual={TODAY: {GROUP: full(**{"2": "no"})}})
    first = candidates(a)[0]
    again = candidates(b)[0]
    assert fingerprint(first[1]) != fingerprint(again[1])
    assert fingerprint(first[1]) == fingerprint(candidates(a)[0][1])


def test_no_tomorrow_daily_if_only_weekly():
    source = fake_source(
        actual={TODAY: {GROUP: full(**{"1": "no"})}},
        weekly={7: {"1": "maybe"}},
    )
    items = candidates(source)
    assert f"{TOMORROW.isoformat()}:{GROUP}" not in [row[0] for row in items]
    assert len(items) == 2
    assert any(row[2] == "week" for row in items)


def test_tomorrow_confirmed_schedule_is_separate():
    s = fake_source(actual={
        TODAY: {GROUP: full(**{"1": "no"})},
        TOMORROW: {GROUP: full(**{"2": "second"})},
    })
    assert {row[0] for row in candidates(s)} == {
        f"{TODAY.isoformat()}:{GROUP}",
        f"{TOMORROW.isoformat()}:{GROUP}",
    }


def test_weekly_forecast_does_not_require_daily_fact():
    source = fake_source(weekly={7: {"1": "maybe"}})
    assert [row[2] for row in candidates(source)] == ["week"]
    source = fake_source(weekly={7: {"1": "maybe"}}, active=False)
    assert candidates(source) == []


def test_weekly_complete_all_white_after_prior_post_cancels_once():
    monday = TODAY - timedelta(days=TODAY.weekday())
    key = f"week:{monday.isoformat()}:{GROUP}"
    state = {key: {"digest": "previous-week", "status": "outages"}}
    event = candidates(fake_source(), state)
    assert len(event) == 1 and event[0][2] == "week_cancel"
    state[key] = {"digest": fingerprint(event[0][1]), "status": "cancelled"}
    assert candidates(fake_source(), state) == []
    assert candidates(fake_source()) == []


def test_missing_weekly_day_not_interpreted_as_weekly_cancellation():
    monday = TODAY - timedelta(days=TODAY.weekday())
    state = {f"week:{monday.isoformat()}:{GROUP}":
             {"digest": "previous-week", "status": "outages"}}
    source = fake_source(weekly={4: None})
    assert candidates(source, state) == []


def test_weekly_active_update_detected():
    a = fake_source(
        actual={TODAY: {GROUP: full(**{"1": "no"})}},
        weekly={7: {"1": "maybe"}},
    )
    b = fake_source(
        actual={TODAY: {GROUP: full(**{"1": "no"})}},
        weekly={7: {"2": "maybe"}},
    )
    week_a = next(row for row in candidates(a) if row[2] == "week")
    week_b = next(row for row in candidates(b) if row[2] == "week")
    assert fingerprint(week_a[1]) != fingerprint(week_b[1])


def test_all_telegram_templates_are_ukrainian():
    spans = [(0, 90, "off"), (120, 150, "maybe")]
    for event, expected in (
        ("new", "Графік відключень"),
        ("changed", "Графік відключень змінено"),
        ("resumed", "Відключення знову заплановано"),
    ):
        t = day_message(TODAY, GROUP, spans, "08.11.2026 12:00", event=event)
        assert expected in t
        assert "1 год 30 хв" in t
        assert "30 хв" in t
        assert "Черга 3.1" in t
        assert "Джерело: ПрикладЕнерго" in t
    c = cancellation_message(TODAY, GROUP)
    assert "Планові відключення скасовано" in c
    assert "гарантовано" not in c
    monday = TODAY - timedelta(days=TODAY.weekday())
    w = weekly_message(monday, GROUP, [(TODAY, [(0, 60)])])
    assert "Тижневий прогноз" in w
    assert "Нд" in w
    assert "Попередній прогноз" in w
    wc = weekly_cancellation_message(monday, GROUP)
    assert "Тижневий прогноз відключень скасовано" in wc


def test_no_personal_address_in_bot_source():
    source = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
    assert 'os.getenv("TEST_QUEUE", "3.1")' not in source
    assert "address_json()" in source
    assert "get_home_num(" not in source


def test_partial_cancellation_and_added_interval_explained():
    previous = [(0, 60, "off"), (120, 180, "off")]
    current = [(0, 30, "off"), (180, 240, "off")]
    text = day_message(TODAY, GROUP, current, event="changed", previous=previous)
    assert "Що змінилося" in text
    assert "Прибрано із запланованих" in text
    assert "00:30–01:00" in text
    assert "02:00–03:00" in text
    assert "Додано заплановані" in text
    assert "03:00–04:00" in text
    assert "Загалом за добу за графіком" in text


def test_unchanged_intervals_have_no_fake_differences():
    spans = [(0, 60, "off")]
    text = day_message(TODAY, GROUP, spans, event="changed", previous=spans)
    assert "Прибрано із запланованих" not in text
    assert "Додано заплановані" not in text



def test_late_daily_schedule_change_alerts_that_slot_covers_current_time():
    current_time=datetime(2026,11,8,16,30,tzinfo=KYIV)
    current=[(16*60,18*60,"off")]
    previous=[(19*60,21*60,"off")]
    assert newly_current_schedule_outage(TODAY,current,previous,current_time)
    notice=day_message(
        TODAY,GROUP,current,event="changed",previous=previous,
        observed_at=current_time,
    )
    assert "час відключення вже настав" in notice
    assert "не підтверджує стан електропостачання" in notice
    assert "Графік відключень змінено" in notice
    assert "Прибрано із запланованих" in notice


def test_no_late_warning_when_slot_was_already_scheduled():
    moment=datetime(2026,11,8,16,30,tzinfo=KYIV)
    current=[(16*60,18*60,"off")]
    assert not newly_current_schedule_outage(TODAY,current,current,moment)
    notice=day_message(TODAY,GROUP,current,event="changed",
                       previous=current,observed_at=moment)
    assert "час відключення вже настав" not in notice


def test_no_late_warning_for_future_or_tomorrow_or_only_possible_slot():
    now=datetime(2026,11,8,16,30,tzinfo=KYIV)
    assert not newly_current_schedule_outage(TODAY,[(17*60,18*60,"off")],None,now)
    assert not newly_current_schedule_outage(TOMORROW,[(16*60,18*60,"off")],None,now)
    assert not newly_current_schedule_outage(TODAY,[(16*60,18*60,"maybe")],None,now)


def test_day_message_full_day_total_includes_past_outages():
    now = datetime(2026, 11, 8, 16, 0, tzinfo=KYIV)
    original = [(60, 120, "off"), (1000, 1060, "off")]
    from bot import upcoming_spans
    visible = upcoming_spans(TODAY, original, now)
    assert len(visible) == 1
    text = day_message(TODAY, GROUP, visible, observed_at=now,
                       total_spans=original)
    assert "Загалом за добу" in text
    assert "2 год" in text
    assert "01:00–02:00" not in text



def test_weekly_excludes_past_and_confirmed_daily_date_without_changing_source():
    from bot import weekly_message
    monday = date(2026, 11, 16)
    entries = [
        (date(2026, 11, 19), ((330, 750),)),
        (date(2026, 11, 20), ((150, 570), (780, 1200))),
        (date(2026, 11, 21), ((0, 390), (600, 1020))),
    ]
    before = list(entries)
    text = weekly_message(
        monday, GROUP, entries,
        observed_at=datetime(2026, 11, 20, 1, 9, tzinfo=KYIV),
        confirmed_days={date(2026, 11, 20)},
    )
    assert text is not None
    assert "Чт 19.11" not in text
    assert "Пт 20.11" not in text
    assert "Сб 21.11" in text
    assert "00:00–06:30" in text
    assert "добовим графіком" in text
    assert entries == before


def test_weekly_no_message_when_all_dates_are_past_or_daily_confirmed():
    from bot import weekly_message
    monday = date(2026, 11, 16)
    assert weekly_message(
        monday, GROUP,
        [(date(2026, 11, 19), ((60, 180),)),
         (date(2026, 11, 20), ((150, 570),))],
        observed_at=datetime(2026, 11, 20, 1, 9, tzinfo=KYIV),
        confirmed_days={date(2026, 11, 20)},
    ) is None


def test_daily_message_explicitly_supersedes_weekly_preview():
    from bot import day_message
    message = day_message(
        date(2026, 11, 20), GROUP,
        [(780, 1020, "off"), (1410, 1440, "off")],
    )
    assert "Добовий графік ПрикладЕнерго має пріоритет" in message


def test_weekly_forecast_digest_is_not_clock_dependent():
    src = fake_source(weekly={7: {"1": "maybe"}})
    first = next(row for row in candidates(src) if row[2] == "week")
    assert fingerprint(first[1]) == fingerprint(
        next(row for row in candidates(src) if row[2] == "week")[1]
    )


def test_address_notice_combines_confirmed_hours_on_one_day():
    now = datetime(2026, 11, 28, 6, 51, tzinfo=KYIV)
    record = {"status": "active", "start": "28.11.2026 04:11", "end": "28.11.2026 07:30"}
    labels = dict(enumerate(("00-04", "04:00-07:30", "07:30-13:00", "13:00-16:30",
                             "16:30-22:00", "22-24")))
    slots = {str(key): "no" if key % 2 else "yes" for key in labels}
    labels = {str(key): value for key, value in labels.items()}
    source = fake_source({now.date(): {GROUP: slots}})
    source.preset.time_zone = labels
    assert address_notice_with_schedule(record, now, source, [GROUP], False) == (
        "Сб 28.11 (9 год)\n• 04:00–07:30\n• 04:11–07:30 (окреме повідомлення)\n• 13:00–16:30\n• 22:00–24:00")


def test_evening_address_notice_keeps_earlier_schedule_and_closes_day_at_24():
    now = datetime(2026, 11, 28, 22, 51, tzinfo=KYIV)
    record = {"status": "active", "start": "28.11.2026 22:21", "end": "29.11.2026 00:00"}
    labels = {"1": "00:00-13:09", "2": "13:09-16:30", "3": "16:30-22:00", "4": "22-24"}
    slots = {"1": "yes", "2": "no", "3": "yes", "4": "no"}
    source = fake_source({now.date(): {GROUP: slots}})
    source.preset.time_zone = labels
    assert address_notice_with_schedule(record, now, source, [GROUP], False) == (
        "Сб 28.11 (5 год 21 хв)\n• 13:09–16:30\n• 22:00–24:00\n• 22:21–24:00 (окреме повідомлення)")
    assert address_notice_with_schedule(record, now, None, [], False) == "Сб 28.11 (1 год 39 хв)\n• 22:21–24:00 (окреме повідомлення)"
    record["end"] = "29.11.2026 00:15"
    assert address_notice_with_schedule(record, now, None, [], False) == "Сб 28.11 (1 год 39 хв)\n• 22:21–24:00 (окреме повідомлення)\n\nНд 29.11 (0 год 15 хв)\n• 00:00–00:15 (окреме повідомлення)"


def test_overnight_address_notice_adds_today_schedule_after_address_window():
    now = datetime(2026, 11, 29, 0, 51, tzinfo=KYIV)
    record = {"status": "active", "start": "28.11.2026 22:21", "end": "29.11.2026 04:00"}
    source = fake_source({now.date(): {GROUP: {"1": "no", "2": "yes", "3": "no"}}})
    source.preset.time_zone = {"1": "00:00-01:30", "2": "01:30-11:00", "3": "11:00-24:00"}
    assert address_notice_with_schedule(record, now, source, [GROUP], False) == (
        "Сб 28.11 (1 год 39 хв)\n• 22:21–24:00 (окреме повідомлення)\n\nНд 29.11 (17 год)\n• 00:00–01:30\n• 00:00–04:00 (окреме повідомлення)\n• 11:00–24:00")


def test_compact_schedule_keeps_every_interval_and_reads_legacy_history():
    day = date(2026, 11, 16)
    spans = [(60 * i, 60 * i + 30, "off") for i in range(5)]
    for count in (1, 2, 4, 5):
        expected_total = {1: "0 год 30 хв", 2: "1 год", 4: "2 год", 5: "2 год 30 хв"}[count]
        message = compact_daily_message(day, reversed(spans[:count]))
        assert message.splitlines() == [f"Пн 16.11 ({expected_total})"] + [
            f"• {i:02}:00–{i:02}:30" for i in range(count)]
        for block in (message, message.replace("• ", "")):
            cache = {"groups": ["q"], "records": {day.isoformat(): {"q": block}}}
            assert cached_board_spans(cache, "q", day) == [list(slot) for slot in spans[:count]]


def test_two_day_address_update_preserves_full_dates_and_uses_saved_day():
    now = datetime(2026, 11, 29, 23, 41, tzinfo=KYIV)
    day = now.date()
    tomorrow = day + timedelta(days=1)
    record = {"status": "active", "start": "29.11.2026 23:19", "end": "30.11.2026 01:30"}
    labels = ["00:00-01:30", "01:30-07:00", "07:00-10:30", "10:30-16:00",
              "16:00-20:30", "20:30-23:00", "23:00-24:00"]
    def slots(*off):
        return {str(i): "no" if i in off else "yes" for i in range(len(labels))}
    source = fake_source({day: {GROUP: slots(0, 6)}, tomorrow: {GROUP: slots(0, 2, 4)}})
    source.preset.time_zone = dict(zip(slots(), labels))
    expected = ("Нд 29.11 (2 год 30 хв)\n• 00:00–01:30\n• 23:00–24:00\n• 23:19–24:00 (окреме повідомлення)\n\n"
                "Пн 30.11 (9 год 30 хв)\n• 00:00–01:30\n• 07:00–10:30\n• 16:00–20:30")
    assert address_notice_with_schedule(record, now, source, [GROUP], False) == expected
    source.fact.days.pop(str(int(now.replace(hour=0, minute=0).timestamp()) + 86400))
    state = {f"{tomorrow}:{GROUP}": {"spans": [[0, 90, "off"], [420, 630, "off"], [960, 1230, "off"]]}}
    assert address_notice_with_schedule(record, now, source, [GROUP], False, state) == expected


def test_address_union_daily_header_regression():
    from bot import insert_address_line
    block = "Вт 15.12 (10 год)\n• 10:00–16:30\n• 19:00–22:30"
    assert insert_address_line(block, "• 00:27–16:30 (окреме повідомлення)") == (
        "Вт 15.12 (19 год 33 хв)\n• 00:27–16:30 (окреме повідомлення)\n• 10:00–16:30\n• 19:00–22:30")
    assert insert_address_line(block, "• 00:00–24:00 (окреме повідомлення)").startswith("Вт 15.12 (24 год)\n")
