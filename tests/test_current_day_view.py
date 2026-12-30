from datetime import datetime, timedelta

from bot import KYIV, current_day_view

NOW = datetime(2026, 12, 4, 10, 31, tzinfo=KYIV)
LABELS = {"1": "00-12", "2": "12-20", "3": "20-24"}
NONE = (None, None)


def view(rows, old=None, window=NONE, minutes=0):
    now = NOW + timedelta(minutes=minutes)
    return current_day_view(now.date(), rows, LABELS, window, now, False, old or {})


def test_partial_loss_recheck_and_recovery():
    full, _, _ = view({"1": "no", "2": "yes", "3": "no"})
    partial, block, message = view({"2": "second", "3": "unknown"}, full, minutes=5)
    assert message == block and "16:00–20:00" in block and "Неповні дані графіка" in block
    assert "00:00–12:00" not in block and "20:00–24:00" not in block
    missing, block, message = view(None, partial, minutes=10)
    assert message is None and not block and missing["confirmed"] == full["confirmed"]
    _, block, message = view(None, missing, minutes=15)
    assert message is None and not block
    empty, block, message = view(dict.fromkeys(LABELS, "yes"), missing)
    assert not block and message
    assert view(dict.fromkeys(LABELS, "yes"), empty)[1:] == ("", None)
    assert view(None, empty)[1:] == ("", None)


def test_address_only_then_identical_daily_interval():
    window = NOW.replace(hour=12, minute=0), NOW.replace(hour=20, minute=0)
    old, block, message = view(None, window=window)
    assert "окреме повідомлення" in block and message == block
    rows = {"1": "yes", "2": "no", "3": "yes"}
    record, block, message = view(rows, old, window)
    assert message is None and "окреме" not in block
    rows["3"] = "second"
    _, block, message = view(rows, record, window)
    assert message == block and "22:00–24:00" in message and "окреме" not in message


def test_missing_day_clears_pin_without_warning(tmp_path, monkeypatch):
    import asyncio
    import bot
    import schedule_board
    from test_house_reliability import _late_test_setup

    _, current, _ = _late_test_setup(tmp_path, monkeypatch, {"1": "yes", "2": "yes", "3": "no"})
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    monkeypatch.setenv("TELEGRAM_SCHEDULE_BOARD", "true")
    instant = [bot.datetime.now(KYIV)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant[0].astimezone(tz or KYIV)

    monkeypatch.setattr(bot, "datetime", Clock)
    sends, edits, pins = [], [], []
    def send(_token, _chat, text, **kwargs):
        sends.append(text)
        return len(sends)
    def edit(_token, method, **kwargs):
        assert method == "editMessageText"
        edits.append((kwargs["message_id"], kwargs["text"]))
    def pin(state, text, chat, call, send, persist):
        state["board:pin"] = {"id": 80}
        persist()
        pins.append(text)

    monkeypatch.setattr(bot, "telegram_send", send)
    monkeypatch.setattr(schedule_board, "api", edit)
    monkeypatch.setattr(schedule_board, "update_pin", pin)
    asyncio.run(bot.once())
    original = bot.get_schedule
    async def missing(*args):
        source, groups = await original(*args)
        source.fact.days.clear()
        return source, groups
    monkeypatch.setattr(bot, "get_schedule", missing)
    for _ in range(2):
        instant[0] += timedelta(minutes=5)
        asyncio.run(bot.once())
    assert len(sends) == 1 and not edits
    assert pins[-1] == "Опублікованих інтервалів відключень немає."
    instant[0] += timedelta(days=1)
    asyncio.run(bot.once())
    assert len(sends) == 1 and "19.11" not in pins[-1]


def test_only_visible_changes_trigger_publication():
    rows = {"1": "yes", "2": "no", "3": "yes"}
    full, text, _ = view(rows)
    partial, block, message = view({"2": "no"}, full)
    assert block.startswith(text) and "Неповні дані графіка" in block and message is None
    assert view(rows, partial)[1:] == (text, None)
    assert view({"1": "yes"}, partial)[1:] == ("", None)
    window = NOW.replace(hour=12, minute=0), NOW.replace(hour=20, minute=0)
    _, block, message = view(None, full, window)
    assert "окреме повідомлення" in block and "Актуальність" not in block
    assert message is None


def test_failed_request_preserves_pin_and_history(tmp_path, monkeypatch):
    import asyncio
    import bot
    import pytest
    import schedule_board
    from test_house_reliability import _late_test_setup

    path, _, sent = _late_test_setup(tmp_path, monkeypatch, {"1": "yes", "2": "yes", "3": "no"})
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    monkeypatch.setenv("TELEGRAM_SCHEDULE_BOARD", "true")
    pins = []
    def pin(state, text, *args):
        state["board:pin"] = {"id": 80}
        pins.append(text)
        args[-1]()
    monkeypatch.setattr(schedule_board, "update_pin", pin)
    asyncio.run(bot.once())
    key = "2026-11-19:GPV3.1:view"
    prior = bot.state_read(path)[key]
    async def offline(*args):
        raise TimeoutError
    monkeypatch.setattr(bot, "get_schedule", offline)
    with pytest.raises(RuntimeError, match="provider_schedule"):
        asyncio.run(bot.once())
    assert bot.state_read(path)[key] == prior
    assert len(pins) == 2 and len(sent) == 1
    assert "недоступний" in pins[-1] and "20:00–24:00" in pins[-1]
    assert "Перевірено 19.11.2026 20:30" in pins[-1]


def test_compact_house_follows_new_queues_across_restarts(tmp_path, monkeypatch):
    import asyncio
    import bot
    import provider_transport
    import schedule_board
    from test_house_reliability import setup, setup_address, _late_schedule, _FixedDatetime

    path = tmp_path / "state.json"
    setup(monkeypatch, path)
    address = setup_address(monkeypatch)
    monkeypatch.setattr(bot, "datetime", _FixedDatetime)
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    monkeypatch.setenv("TELEGRAM_SCHEDULE_BOARD", "true")
    monkeypatch.setattr(bot.time, "sleep", lambda _: None)
    sent, pins = [], []
    async def load(config):
        source, _ = _late_schedule({})
        table = next(iter(source.fact.days.values()))
        for group, slot in zip(("GPV3.1", "GPV8.2", "GPV9.1"), ("no", "second", "first")):
            table[group] = {"1": "yes", "2": "yes", "3": slot}
        return source
    monkeypatch.setattr(provider_transport, "get_schedule", load)
    monkeypatch.setattr(bot, "telegram_send", lambda t, c, text, **kw: sent.append(text))
    monkeypatch.setattr(schedule_board, "update_pin", lambda state, text, *args: pins.append(text))
    asyncio.run(bot.once())
    for queue, span in (("GPV8.2", "22:00–24:00"), ("GPV9.1", "20:00–22:00")):
        sent.clear()
        address["queues"] = [queue]
        asyncio.run(bot.once())
        asyncio.run(bot.once())
        assert len(sent) == 2
        assert queue in sent[0] and "Змінилися" in sent[0]
        assert span in sent[1] and span in pins[-1]
        assert "20:00–24:00" not in pins[-1]


def test_empty_schedule_with_address_event_across_midnight():
    now = datetime(2026, 12, 26, 21, 36, tzinfo=KYIV)
    window = now.replace(hour=20, minute=56), (
        now + timedelta(days=1)).replace(hour=0, minute=56)
    clear = dict.fromkeys(LABELS, "yes")
    for day, expected in [
        (now.date(), "Сб 26.12 (3 год 4 хв)\n• 20:56–24:00 (окреме повідомлення)"),
        (now.date() + timedelta(days=1), "Нд 27.12 (0 год 56 хв)\n• 00:00–00:56 (окреме повідомлення)"),
    ]:
        record, block, message = current_day_view(day, clear, LABELS, window, now, False, {})
        assert block == message == expected
        assert record["status"] == "full" and record["spans"] == []
        assert current_day_view(day, clear, LABELS, window, now, False, record)[1:] == (expected, None)
        # Unknown table data must not turn an address event into a cancellation.
        assert current_day_view(day, None, LABELS, window, now, False, record)[1:] == (expected, None)


def test_confirmed_cancellation_without_address_still_notifies_once():
    record, _, _ = view({"1": "yes", "2": "no", "3": "yes"})
    clear = dict.fromkeys(LABELS, "yes")
    updated, block, message = view(clear, record)
    assert block == ""
    assert message == "Пт 04.12 (0 год)\nВідключень за графіком немає"
    assert view(clear, updated)[1:] == ("", None)
