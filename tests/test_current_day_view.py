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
    assert message == block and "16:00–20:00" in block and "неповний" in block
    assert "00:00–12:00" not in block and "20:00–24:00" not in block
    missing, block, message = view(None, partial, minutes=10)
    assert message == block and "Актуальність" in block and "•" not in block
    _, block, message = view(None, missing, minutes=15)
    assert message is None and "10:31" in block and "10:46" in block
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


def test_missing_day_edits_delivered_warning_without_another_send(tmp_path, monkeypatch):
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
    assert len(sends) == 2 and edits == [(2, pins[-1])]
    assert "20:30" in pins[-1] and "20:40" in pins[-1] and "•" not in pins[-1]
    instant[0] += timedelta(days=1)
    asyncio.run(bot.once())
    assert len(sends) == 2 and "19.11" not in pins[-1]
