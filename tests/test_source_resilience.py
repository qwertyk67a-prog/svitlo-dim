import asyncio
import pytest
import alerts
import bot
import provider_transport
import schedule_board
from test_house_reliability import _late_test_setup, address_entry

FULL = {"1": "yes", "2": "yes", "3": "no"}


async def offline(*args):
    raise TimeoutError


def scenario(tmp_path, monkeypatch):
    path, current, sent = _late_test_setup(tmp_path, monkeypatch, FULL)
    monkeypatch.setattr(bot, "COMPACT_DAILY_SCHEDULE", True)
    monkeypatch.setattr(bot.time, "sleep", lambda _: None)
    monkeypatch.setenv("TELEGRAM_SCHEDULE_BOARD", "true")
    pins = []

    def pin(state, text, *args):
        state["board:pin"] = {"id": 80}
        pins.append(text)
        args[-1]()
    monkeypatch.setattr(schedule_board, "update_pin", pin)
    return path, current, sent, pins


def failed(problem="address_lookup"):
    with pytest.raises(RuntimeError, match=problem):
        asyncio.run(bot.once())


@pytest.mark.parametrize("queues", [[], ["GPV3.1"]])
def test_direct_event_without_binding_or_table(tmp_path, monkeypatch, queues):
    path, current, sent, pins = scenario(tmp_path, monkeypatch)

    async def address(*args):
        entry = address_entry(queues)
        entry.start_date = "19.11.2026 21:00"
        entry.end_date = "19.11.2026 22:00"
        return entry
    monkeypatch.setattr(alerts, "fetch_address_status", address)
    monkeypatch.setattr(bot, "get_schedule", offline)
    for _ in range(2):
        failed("provider_schedule" if queues else "address_lookup")
    assert len(sent) == 1 and "21:00–22:00" in sent[0] and "За адресою" in sent[0]
    assert not pins


def test_cached_change_then_empty_and_confirmed_cancel(tmp_path, monkeypatch):
    path, current, sent, pins = scenario(tmp_path, monkeypatch)
    asyncio.run(bot.once())
    lookup = alerts.fetch_address_status
    monkeypatch.setattr(alerts, "fetch_address_status", offline)
    current["source"] = dict(FULL, **{"3": "second"})
    failed()
    failed()
    assert len(sent) == 2 and "Орієнтовний" in sent[-1] and "22:00–24:00" in pins[-1]
    current["source"] = dict(FULL, **{"3": "yes"})
    failed()
    assert len(sent) == 2 and "скасовано" not in pins[-1]
    monkeypatch.setattr(alerts, "fetch_address_status", lookup)
    asyncio.run(bot.once())
    asyncio.run(bot.once())
    assert len(sent) == 3 and "немає" in sent[-1] and "Орієнтовний" not in pins[-1]


def test_conflict_invalidates_cache_even_after_restart(tmp_path, monkeypatch):
    path, current, sent, pins = scenario(tmp_path, monkeypatch)
    asyncio.run(bot.once())

    async def conflict(*args):
        return address_entry(["unknown"])
    monkeypatch.setattr(alerts, "fetch_address_status", conflict)
    current["source"] = dict(FULL, **{"3": "second"})
    failed()
    monkeypatch.setattr(alerts, "fetch_address_status", offline)
    failed()
    assert len(sent) == 1 and "22:00" not in pins[-1]
    assert "house:last_verified_at" not in bot.state_read(path)


def test_total_failure_probes_independent_table(tmp_path, monkeypatch):
    path, current, sent, pins = scenario(tmp_path, monkeypatch)
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("CHECK_SOURCE_HEALTH", "true")
    monkeypatch.setenv("ANNOUNCEMENTS_ENABLED", "true")
    monkeypatch.setattr(alerts, "fetch_address_status", offline)
    monkeypatch.setattr(alerts, "fetch_official_page", lambda: "")
    monkeypatch.setattr(provider_transport, "get_schedule", offline)
    failed()
    assert {"directory=failed", "daily=failed", "feed=failed", "assessed=yes"} <= set(output.read_text().splitlines())
    assert len(sent) == 1 and "недоступні" in sent[0] and not pins
    failed()
    assert len(sent) == 1
