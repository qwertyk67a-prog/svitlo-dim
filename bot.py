"""Automatic outage schedule notifications for one configured home."""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

KYIV = ZoneInfo("Europe/Kyiv")
from power_config import provider_config, operator_label, official_site, address_json, checkpoint_namespace
from house_reliability import queue_label
LOG = logging.getLogger("outage-bot")


COMPACT_DAILY_SCHEDULE = True
GROUP_REMINDER_LEAD = timedelta(minutes=15, seconds=30)


def schedule_date(day, spans=None):
    weekday = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")[day.weekday()]
    label = f"{weekday} {day:%d.%m}"
    if spans is None:
        return label
    hours, minutes = divmod(duration(spans), 60)
    remainder = f" {minutes} хв" if minutes else ""
    return f"{label} ({hours} год{remainder})"


def interval_line(start, end):
    return f"• {clock(start)}–{clock(end)}"


def compact_forecast_day(day, spans, group=None, observed_at=None):
    header = schedule_date(day, spans)
    if group is not None:
        header += " · Черга " + html.escape(queue_label(group))
    times = [
        ("• Можливе відключення " + clock(slot[0]) + "–" + clock(slot[1])
         if len(slot) > 2 and slot[2] == "maybe" else interval_line(*slot[:2]))
        for slot in upcoming_spans(day, spans, observed_at)]
    empty = "До кінця доби відключень не передбачено" if spans and not times else "Відключень не передбачено"
    return "\n".join([header, *(times or [empty])])


def cached_board_spans(cache, group, day):
    """Read the previous displayed day, including checkpoints predating start notices."""
    if cache.get("groups") != [group]:
        return []
    block = cache.get("records", {}).get(day.isoformat(), {}).get(group)
    if block is not None:
        spans = []
        mode = "off"
        for line in block.splitlines():
            if line == "Відключення:":
                mode = "off"
            if line == "Можливі відключення:":
                mode = "maybe"
            line = line.removeprefix("• ")
            if re.fullmatch(r"\d{2}:\d{2}–\d{2}:\d{2}", line):
                spans.append([*time_range(line), mode])
        return spans
    return []


def compact_daily_message(day, spans, *, group=None, conditional=False):
    spans = sorted(spans)
    date_line = schedule_date(day, spans)
    if group is not None:
        date_line += " · Черга " + html.escape(queue_label(group))
    lines = [date_line]
    if not spans:
        lines.append("Відключення за графіком скасовано")
        return "\n".join(lines)
    previous_mode = None
    for a, b, status in spans:
        mode = "maybe" if conditional else status
        if mode != previous_mode and (mode == "maybe" or group is not None or previous_mode is not None):
            lines.append("Можливі відключення:" if mode == "maybe" else "Відключення:")
        lines.append(interval_line(a, b))
        previous_mode = mode
    return "\n".join(lines)


def extra_address_line(day, window, block):
    start, end = window
    midnight = datetime.combine(day, datetime.min.time(), KYIV)
    if not start or not end:
        return ""
    begin = max(start, midnight)
    finish = min(end, midnight + timedelta(days=1))
    if finish <= begin:
        return ""
    a = begin.hour * 60 + begin.minute
    b = 1440 if finish.date() != day else finish.hour * 60 + finish.minute
    line = interval_line(a, b)
    if line in block.splitlines():
        return ""
    return line + " (окреме повідомлення)"


def insert_address_line(block, extra):
    """Insert an address row, suppress empty-plan text, and count the interval union."""
    # The absence or cancellation of scheduled outages is not the absence of
    # an address outage. Keep this presentation rule shared by all callers.
    rows = [row for row in block.splitlines() if row not in (
        "Відключень за графіком немає", "Відключення за графіком скасовано",
    )]
    start = extra.removeprefix("• ")[:5]
    pattern = r"^(?:• )?(?:Можливе відключення )?(\d{2}:\d{2}–\d{2}:\d{2})(?: \(окреме повідомлення(?:; [^)]*)?\))?$"
    for index, row in enumerate(rows):
        match = re.match(pattern, row)
        if match and match[1][:5] > start:
            if index and rows[index - 1] in ("Можливі відключення:", "Відключення:"):
                index -= 1
            rows.insert(index, extra)
            break
    else:
        rows.append(extra)
    spans = [time_range(match[1]) for row in rows if (match := re.fullmatch(pattern, row))]
    hours, minutes = divmod(duration(spans), 60)
    total = f" ({hours} год" + (f" {minutes} хв" if minutes else "") + ")"
    for index, row in enumerate(rows):
        match = re.match(r"^([А-Яа-яІіЇїЄє]{2} \d{2}\.\d{2})(?: \(\d+ год(?: \d+ хв)?\))?", row)
        if match:
            rows[index] = match[1] + total + row[match.end():]
            break
    return "\n".join(rows)


def resident_plan(state, source, group, window, now, conditional):
    """Use the last published spans as the baseline for both Telegram views."""
    old = state.get("board:daily", {})
    previous = old.get("days", {}) if old.get("group") == group else {}
    days = {}
    changed = False
    tables = {datetime.fromtimestamp(int(stamp), KYIV).date(): rows
              for stamp, rows in (source.fact.days.items() if source and source.fact else ())}
    start, end = window
    for day in (now.date(), now.date() + timedelta(days=1)):
        key = day.isoformat()
        saved = previous.get(key)
        if saved is None and not old:
            legacy = state.get(f"{key}:{group}")
            if isinstance(legacy, dict) and "spans" in legacy:
                saved = [[a, b, "maybe" if legacy.get("conditional") else mode]
                         for a, b, mode in legacy["spans"]]
        rows = tables.get(day, {}).get(group)
        spans = parse_verified(rows, source.preset.time_zone) if rows is not None else None
        if spans is None:
            if saved is None:
                if end and end > now and extra_address_line(day, window, ""):
                    days[key] = None
                continue
            spans = saved
        elif conditional:
            spans = [(a, b, "maybe") for a, b, mode in spans]
        old_sig = upcoming_signature(day, [tuple(slot) for slot in saved or ()], now)
        new_sig = upcoming_signature(day, [tuple(slot) for slot in spans], now)
        days[key] = [list(slot) for slot in spans]
        changed |= old_sig != new_sig
    record = {"group": group, "days": days}
    blocks = []
    extras = {}
    for key, spans in days.items():
        lines = [schedule_date(datetime.fromisoformat(key), spans)]
        for a, b, mode in spans or ():
            prefix = "Можливе відключення " if mode == "maybe" else ""
            lines.append(f"• {prefix}{clock(a)}–{clock(b)}")
        if spans == []:
            lines.append("Відключень за графіком немає")
        block = "\n".join(lines)
        extra = extra_address_line(datetime.fromisoformat(key).date(), window, block) if end and end > now else ""
        if extra:
            extras[key] = extra
            block = insert_address_line(block, extra)
        blocks.append(block)
    record["address_lines"] = extras
    changed |= any(old.get("address_lines", {}).get(key) != line for key, line in extras.items())
    return record, "\n\n".join(blocks), changed


def daily_evidence(rows, labels):
    full = parse_verified(rows, labels)
    if full is not None:
        return "full", full
    # Only individually recognized slots can contribute to a partial plan.
    recognized = {}
    for key, value in (rows.items() if isinstance(rows, dict) else ()):
        if key not in labels:
            continue
        try:
            _, unknown = intervals({key: value}, labels)
        except (ValueError, RuntimeError):
            continue
        if not unknown:
            recognized[key] = value
    if not recognized:
        return "missing", []
    return "partial", intervals(recognized, labels)[0]


def current_day_view(day, rows, labels, window, now, conditional, old, history=()):
    status, spans = daily_evidence(rows, labels)
    spans = [[a, b, "maybe" if conditional else mode] for a, b, mode in spans]
    confirmed = old.get("confirmed")
    if status == "full":
        confirmed = now.strftime("%d.%m.%Y %H:%M")
    tracked = bool(spans) or (status != "full" and old.get("tracked", False))
    header = schedule_date(day, spans if spans or status == "full" else None)
    lines = [header]
    if status == "full" and not spans:
        lines.append("Відключень за графіком немає")
    for a, b, mode in spans:
        prefix = "Можливе відключення " if mode == "maybe" else ""
        lines.append(f"• {prefix}{clock(a)}–{clock(b)}")
    block = "\n".join(lines)
    extra = extra_address_line(day, window, block) if window[1] and window[1] > now else ""
    visible = list(spans)
    if extra:
        block = insert_address_line(block, extra)
        visible.append([*time_range(extra.split()[1]), "off"])
    from address_history import day_entries
    history_note = False
    for a, b, line in day_entries(history, day, now):
        base = line.split(" (окреме повідомлення", 1)[0]
        if base in block.splitlines() or any(r.startswith(base + " (окреме повідомлення") for r in block.splitlines()):
            continue
        block = insert_address_line(block, line)
        visible.append([*time_range(base.split()[1]), "off"])
        history_note |= "; " in line
    if status == "partial" and visible:
        block += "\n⚠️ Неповні дані графіка."
    if history_note:
        block += "\nСума за опублікованими інтервалами, не фактична тривалість."
    # Keep evidence metadata private. Only actual intervals belong on the board.
    if not visible:
        block = ""
    record = dict(status=status, confirmed=confirmed, tracked=bool(tracked),
                  visible=sorted(visible), spans=spans, address_line=extra)
    before = old.get("visible", [])
    changed = before != record["visible"]
    # Compare complete original bounds for ongoing outages, but let elapsed
    # intervals and expired address announcements leave the board silently.
    changed = changed and sorted(upcoming_spans(day, before, now)) != sorted(upcoming_spans(day, record["visible"], now))
    notify = bool(block) and changed
    if not block and status == "full" and old.get("tracked") and (old.get("status") != "full" or upcoming_spans(day, before, now)):
        notify = True
    message = block or (header + "\nВідключень за графіком немає")
    return record, block, message if notify else None


def address_window(record):
    from alerts import exact_provider_time
    if not isinstance(record, dict) or record.get("status") != "active":
        return None, None
    return exact_provider_time(record.get("start")), exact_provider_time(record.get("end"))


def address_already_announced(value, old, state, groups, now, conditional):
    window = address_window(value)
    start, end = window
    old_start, old_end = address_window(old)
    if start and end and window == (old_start, old_end):
        return not old or value.get("category") == old.get("category")
    if (start and old_start and not end and not old_end
            and value.get("end") == old.get("end") and max(start, now) == max(old_start, now)):
        return True
    if not start or not end or end <= now or start >= end or not groups:
        return False
    day = start.date()
    while day <= (end - timedelta(microseconds=1)).date():
        midnight = datetime.combine(day, datetime.min.time(), KYIV)
        a = max(start, midnight)
        b = min(end, midnight + timedelta(days=1))
        bounds = (a.hour * 60 + a.minute, 1440 if b.date() != day else b.hour * 60 + b.minute)
        for group in groups:
            published = state.get(f"{day.isoformat()}:{group}") or {}
            if not isinstance(published, dict) or published.get("status") != "outages":
                return False
            if not any((x, y) == bounds for x, y, mode in published.get("spans", ())):
                return False
        day += timedelta(days=1)
    return True


def compact_address_message(value, now):
    from alerts import parse_provider_date
    if value["status"] == "expired":
        return (schedule_date(now) + "\nОновлено час завершення:\n"
                + html.escape(value["end"]))
    start, end = address_window(value)
    day = start or parse_provider_date(value.get("start")) or end or now

    if start and end and start < end:
        blocks = []
        cursor = start
        while cursor < end:
            midnight = datetime.combine(cursor.date() + timedelta(days=1), datetime.min.time(), KYIV)
            stop = min(end, midnight)
            finish = 1440 if stop == midnight else stop.hour * 60 + stop.minute
            begin = cursor.hour * 60 + cursor.minute
            blocks.append(schedule_date(cursor, [(begin, finish)]) + "\n" + interval_line(begin, finish))
            cursor = stop
        return "\n\n".join(blocks)

    def display(raw, instant):
        if instant:
            return instant.strftime("%H:%M" if instant.date() == day.date() else "%d.%m.%Y %H:%M")
        return html.escape(str(raw or ""))

    beginning = display(value.get("start"), start)
    finish = display(value.get("end"), end)
    if start and end and end == datetime.combine(start.date() + timedelta(days=1), datetime.min.time(), KYIV):
        finish = "24:00"
    if beginning and finish:
        detail = beginning + "–" + finish
    elif finish:
        detail = "До " + finish
    elif beginning:
        detail = "З " + beginning + ", час завершення невідомий"
    else:
        detail = "Час не вказано"
    return schedule_date(day) + "\n" + detail


def saved_daily_plan(state, day, group, conditional):
    record = (state or {}).get(f"{day.isoformat()}:{group}", {})
    if not isinstance(record, dict):
        record = {}
    if record.get("status") == "cancelled" and "spans" not in record:
        return [], conditional
    if isinstance(record.get("spans"), list):
        return record["spans"], conditional or bool(record.get("conditional"))
    cache = (state or {}).get("board:cache", {})
    if cache.get("groups") == [group] and group in cache.get("records", {}).get(day.isoformat(), {}):
        return cached_board_spans(cache, group, day), conditional
    return None, conditional


def address_notice_with_schedule(value, now, source, groups, conditional, state=None):
    start, end = address_window(value)
    if not (start and end and start < end):
        return compact_address_message(value, now)
    tables = {datetime.fromtimestamp(int(stamp), KYIV).date(): rows
              for stamp, rows in (source.fact.days.items() if source and source.fact and source.preset else ())}
    blocks = []
    cursor = start
    while cursor < end:
        day = cursor.date()
        midnight = datetime.combine(day + timedelta(days=1), datetime.min.time(), KYIV)
        stop = min(end, midnight)
        for group in groups or [None]:
            rows = tables.get(day, {}).get(group)
            spans = parse_verified(rows, source.preset.time_zone) if rows is not None else None
            tentative = conditional
            if spans is None:
                spans, tentative = saved_daily_plan(state, day, group, conditional)
            label = group if len(groups or ()) > 1 else None
            block = (compact_daily_message(day, spans, group=label, conditional=tentative)
                     if spans is not None else schedule_date(day))
            extra = extra_address_line(day, (start, end), block)
            if extra:
                block = insert_address_line(block, extra)
            blocks.append(block)
        cursor = stop
    return "\n\n".join(blocks)


def time_range(label):
    """Parse provider hourly '00-01' and minute-precision '00:00–01:00' slots."""
    source = str(label).strip()
    source = re.sub(r"\s+", "", source).replace("–", "-").replace("—", "-")
    hourly = re.fullmatch(r"(\d{1,2})-(\d{1,2})", source)
    if hourly:
        start_hour, end_hour = map(int, hourly.groups())
        if 0 <= start_hour < 24 and start_hour < end_hour <= 24:
            return start_hour * 60, end_hour * 60
        raise ValueError(f"Неверный часовой интервал постачальник: {label}")
    minute = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", source)
    if not minute:
        raise ValueError(f"Неверная подпись времени: {label}")
    sh, sm, eh, em = map(int, minute.groups())
    if sh > 23 or eh > 24 or sm > 59 or em > 59 or (eh == 24 and em != 0):
        raise ValueError(f"Неверный интервал времени: {label}")
    a, b = sh * 60 + sm, eh * 60 + em
    if a >= b:
        raise ValueError(f"Неверный интервал времени: {label}")
    return a, b


def intervals(slots, labels):
    if not slots or not labels:
        raise RuntimeError("Нет достоверных интервалов постачальник")
    spans = []
    unknown = 0
    for key, status in slots.items():
        if str(key) not in labels:
            raise RuntimeError(f"Нет подписи времени для слота {key}")
        a, b = time_range(labels[str(key)])
        mid = (a + b) // 2
        val = str(getattr(status, "value", status)).lower()
        chunks = {
            "no": [(a, b, "off")],
            "first": [(a, mid, "off")],
            "second": [(mid, b, "off")],
            "maybe": [(a, b, "maybe")],
            "mfirst": [(a, mid, "maybe")],
            "msecond": [(mid, b, "maybe")],
            "yes": [],
        }.get(val)
        if chunks is None:
            unknown += 1
        else:
            spans.extend(chunks)
    spans.sort()
    joined = []
    for a, b, mode in spans:
        if joined and joined[-1][2] == mode and joined[-1][1] == a:
            joined[-1] = (joined[-1][0], b, mode)
        else:
            joined.append((a, b, mode))
    return joined, unknown


def clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def minutes_text(minutes):
    """Ukrainian duration; fractional hours stay precise to the minute."""
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours} год {mins} хв"
    if hours:
        return f"{hours} год"
    return f"{mins} хв"


def duration(spans, kind=None):
    """Count covered minutes once, optionally restricting the outage status."""
    parts = sorted((slot[0], slot[1]) for slot in spans if kind is None or slot[2] == kind)
    total = 0
    if not parts:
        return 0
    start, end = parts[0]
    for a, b in parts[1:]:
        if a <= end:
            end = max(end, b)
        else:
            total += end - start
            start, end = a, b
    return total + end - start


def subtract_spans(before, after):
    """Return merged portions of intervals in before but not in after."""
    result = []
    for a, b in sorted(before):
        remaining = [(a, b)]
        for c, d in sorted(after):
            next_parts = []
            for start, end in remaining:
                if d <= start or c >= end:
                    next_parts.append((start, end))
                else:
                    if start < c:
                        next_parts.append((start, c))
                    if d < end:
                        next_parts.append((d, end))
            remaining = next_parts
        result.extend(remaining)
    merged = []
    for a, b in sorted(result):
        if merged and merged[-1][1] == a:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return merged


def describe_changes(previous, current):
    """Explain removed and added time ranges when prior intervals are available."""
    if previous is None:
        return []
    lines = []
    names = (
        ("off", "✅ Прибрано із запланованих:", "❗ Додано заплановані:"),
        ("maybe", "🟢 Прибрано із можливих:", "🟠 Додано можливі:"),
    )
    for kind, removed_title, added_title in names:
        old = [(a, b) for a, b, status in previous if status == kind]
        new = [(a, b) for a, b, status in current if status == kind]
        removed = subtract_spans(old, new)
        added = subtract_spans(new, old)
        if removed:
            lines.append(removed_title)
            lines.extend(f"• {clock(a)}–{clock(b)}" for a, b in removed)
        if added:
            lines.append(added_title)
            lines.extend(f"• {clock(a)}–{clock(b)}" for a, b in added)
    return lines


def upcoming_spans(day, spans, observed_at):
    """Keep current/future GPV intervals; ignore those fully over today.

    This does not prove electricity has returned. It only avoids disturbing
    residents with late official information about a past interval.
    """
    if observed_at is None or day != observed_at.astimezone(KYIV).date():
        return list(spans or ())
    t = observed_at.astimezone(KYIV)
    minute = t.hour * 60 + t.minute
    return [tuple(s) for s in (spans or ()) if s[1] > minute]


def upcoming_signature(day, spans, observed_at):
    """Compare only remaining plan, clipped at the moment of observation."""
    remaining = upcoming_spans(day, spans, observed_at)
    if observed_at is None or day != observed_at.astimezone(KYIV).date():
        return remaining
    t = observed_at.astimezone(KYIV)
    minute = t.hour * 60 + t.minute
    return [(max(start, minute), end, status)
            for start, end, status in remaining]


def newly_current_schedule_outage(day, spans, previous, observed_at):
    """A provider-confirmed slot covers NOW but prior published plan did not.

    This is a statement about the SCHEDULE, never voltage at the house.
    """
    if observed_at is None:
        return False
    instant = observed_at.astimezone(KYIV)
    if instant.date() != day:
        return False
    minute = instant.hour * 60 + instant.minute
    now_off = any(a <= minute < b and status == "off"
                  for a, b, status in spans)
    before_off = any(a <= minute < b and status == "off"
                     for a, b, status in (previous or ()))
    return now_off and not before_off


def day_message(day, group, spans, updated=None, event="new", previous=None,
                observed_at=None, total_spans=None):
    """Ukrainian daily message, only when there are scheduled/possible outages."""
    if not spans:
        return None
    titles = {
        "new": "⚡️ <b>Графік відключень</b>",
        "changed": "🔄 <b>Графік відключень змінено</b>",
        "resumed": "⚠️ <b>Відключення знову заплановано</b>",
    }
    lines = [
        titles[event],
        f"📅 {day:%d.%m.%Y} · Черга {html.escape(queue_label(group))}",
        f"✅ <b>Добовий графік {html.escape(operator_label())} має пріоритет</b> над попереднім "
        "тижневим прогнозом на цю дату.",
    ]
    if newly_current_schedule_outage(day, spans, previous, observed_at):
        lines.extend([
            "",
            "⚠️ <b>За оновленим графіком час відключення вже настав.</b>",
            "оператор міг повідомити про зміну пізніше фактичного початку.",
            "Графік не підтверджує стан електропостачання конкретної квартири.",
        ])
    if event == "changed":
        details = describe_changes(previous, spans)
        if details:
            lines.extend(["", "<b>Що змінилося:</b>", *details])
    for kind, title in (("off", "🔴 Заплановані відключення:"),
                        ("maybe", "🟠 Можливі відключення:")):
        selected = [(a, b) for a, b, status in spans if status == kind]
        if selected:
            lines.extend(["", f"<b>{title}</b>"])
            lines.extend(f"• {clock(a)}–{clock(b)}" for a, b in selected)
    # Current/future intervals are displayed; totals cover the whole day.
    totals = spans if total_spans is None else total_spans
    confirmed_minutes = duration(totals, "off")
    possible_minutes = duration(totals, "maybe")
    if confirmed_minutes:
        lines.append(f"\n⏱ Загалом за добу за графіком: <b>{minutes_text(confirmed_minutes)}</b>")
    if possible_minutes:
        lines.append(f"⏱ Можливі відключення за добу: <b>{minutes_text(possible_minutes)}</b>")
    if updated:
        lines.append("\nОновлено: " + html.escape(str(updated)))
    lines.append(f'<a href="{html.escape(official_site(), quote=True)}">Джерело: {html.escape(operator_label())}</a>')
    return "\n".join(lines)


def cancellation_message(day, group, updated=None, remaining_today=False):
    """Cancellation is a meaningful change only after a prior outage notice."""
    lines = [
        "✅ <b>Планові відключення скасовано</b>",
        f"📅 {day:%d.%m.%Y} · Черга {html.escape(queue_label(group))}",
        "",
        ("На решту дня відключення за оновленим графіком не заплановані."
         if remaining_today else "За оновленим графіком планових відключень немає."),
    ]
    if updated:
        lines.append("\nОновлено: " + html.escape(str(updated)))
    lines.append(f'<a href="{html.escape(official_site(), quote=True)}">Джерело: {html.escape(operator_label())}</a>')
    return "\n".join(lines)


def weekly_message(monday, group, entries, changed=False,
                   observed_at=None, confirmed_days=()):
    """Show only relevant weekly preview days not covered by provider daily facts.

    This is PRESENTATION ONLY: weekly candidate fingerprints remain based on
    the original seven-day forecast, so the passage of midnight never causes
    a duplicate "forecast changed" notification.
    """
    confirmed = set(confirmed_days)
    current_day = (observed_at.astimezone(KYIV).date()
                   if observed_at is not None else monday)
    visible = [
        (day, spans) for day, spans in entries
        if day >= current_day and day not in confirmed
    ]
    if not visible:
        return None
    sunday = monday + timedelta(days=6)
    lines = [
        "🔄 <b>Тижневий прогноз змінено</b>" if changed else
        "📆 <b>Тижневий прогноз можливих відключень</b>",
        f"Черга {html.escape(queue_label(group))} · {monday:%d.%m}–{sunday:%d.%m.%Y}",
    ]
    weekdays = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")
    for day, spans in visible:
        lines.append(f"\n<b>{weekdays[day.weekday()]} {day:%d.%m}</b>")
        lines.extend(f"• {clock(a)}–{clock(b)}" for a, b in spans)
    lines.append(
        "\n⚠️ Попередній прогноз можливих відключень. "
        "Минулі дати та дні з підтвердженим добовим графіком не показані. "
        f"Для таких днів використовуйте окремий добовий графік {html.escape(operator_label())}."
    )
    lines.append(f'<a href="{html.escape(official_site(), quote=True)}">Джерело: {html.escape(operator_label())}</a>')
    return "\n".join(lines)


def weekly_cancellation_message(monday, group):
    """Only for complete, explicit all-white weekly forecast after a prior notice."""
    sunday = monday + timedelta(days=6)
    return "\n".join([
        "✅ <b>Тижневий прогноз відключень скасовано</b>",
        f"Черга {html.escape(queue_label(group))} · {monday:%d.%m}–{sunday:%d.%m.%Y}",
        "",
        "У оновленій тижневій таблиці планових відключень немає.",
        f'<a href="{html.escape(official_site(), quote=True)}">Джерело: {html.escape(operator_label())}</a>',
    ])


def state_digest(record):
    """Read legacy SHA strings and the new structured state records."""
    if isinstance(record, str):
        return record
    if isinstance(record, dict):
        return record.get("digest")
    return None


def state_status(record):
    """Historical SHA entries were only created for positive outage notices."""
    if isinstance(record, str):
        return "outages"
    if isinstance(record, dict):
        return record.get("status")
    return None


def fingerprint(payload):
    return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()


def parse_verified(slots, labels):
    """Refuse incomplete/unknown tables, especially for all-clear decisions."""
    if not isinstance(slots, dict) or not slots:
        return None
    if set(slots) != set(labels):
        return None
    try:
        spans, unknown = intervals(slots, labels)
    except (ValueError, RuntimeError):
        return None
    if unknown:
        return None
    return spans


def verified_week(source, group, *, keep_mode=False):
    """Return all seven days, including verified empty days, or no forecast."""
    preset = source.preset
    plan = preset.groups.get(group) if preset and preset.is_active else None
    if not plan:
        return None
    week = []
    for weekday in range(1, 8):
        item = plan.get_day(weekday)
        spans = parse_verified(item.slots, preset.time_zone) if item else None
        if spans is None:
            return None
        week.append(tuple(tuple(span) if keep_mode else tuple(span[:2]) for span in spans))
    return week


def weekly_notice(entries, activation, digest, previous, now):
    """Compare both verified schedules at one Kyiv time, including the active slot."""
    days = {day.isoformat(): [list(span) for span in spans] for day, spans in entries}
    record = {"status": "outages", "digest": digest, "days": days, "activation": activation}
    if state_digest(previous) == digest:
        return record, False
    if not isinstance(previous, dict) or previous.get("activation") != activation:
        return record, True
    old_days = previous.get("days")
    if not isinstance(old_days, dict):
        # An older checkpoint has only a hash. A changed plan may affect the future.
        return record, True

    local = now.astimezone(KYIV)
    today = local.date().isoformat()
    minute = local.hour * 60 + local.minute

    def remaining(schedule):
        return [(day, max(start, minute) if day == today else start, end)
                for day, spans in sorted(schedule.items()) if day >= today
                for start, end in spans if day > today or end > minute]

    return record, remaining(old_days) != remaining(days)


def collect_notifications(source, group, today, state=None, report_empty_week=False):
    """
    Return notification candidates only for actual changes.

    Missing/unreadable data are not equivalent to cancellation.
    Complete all-white tables are cancellation evidence only if state
    proves that a positive notice was sent previously.
    """
    state = state or {}
    labels = source.preset.time_zone if source.preset else None
    if not labels:
        LOG.info("Немає часових інтервалів оператор; публікацій немає")
        return []

    actual = {}
    if source.fact:
        for stamp, group_map in source.fact.days.items():
            day = datetime.fromtimestamp(int(stamp), KYIV).date()
            if day in (today, today + timedelta(days=1)):
                actual[day] = group_map

    result = []
    for day in (today, today + timedelta(days=1)):
        key = f"{day.isoformat()}:{group}"
        slots = actual.get(day, {}).get(group)
        spans = parse_verified(slots, labels)
        if spans is None:
            continue
        if spans:
            # Maintain the legacy hash to avoid duplicate announcements
            # when deploying the new state-aware bot.
            payload = (day.isoformat(), group, True, spans, 0)
            result.append((key, payload, "day", (day, spans, source.fact.update)))
        elif state_status(state.get(key)) == "outages":
            payload = (day.isoformat(), group, "cancelled")
            result.append((key, payload, "day_cancel", (day, source.fact.update)))

    monday = today - timedelta(days=today.weekday())
    week_key = f"week:{monday.isoformat()}:{group}"
    week = verified_week(source, group)
    all_seven_verified = week is not None
    entries = [(monday + timedelta(days=n), spans)
               for n, spans in enumerate(week or []) if spans]

    if all_seven_verified and (entries or report_empty_week):
        # Maintain prior weekly hash for previously sent weekly forecasts.
        payload = (monday.isoformat(), group,
                   tuple((day.isoformat(), spans) for day, spans in entries))
        result.append((week_key, payload, "week", (monday, entries)))
    elif all_seven_verified and not entries and state_status(state.get(week_key)) == "outages":
        payload = (monday.isoformat(), group, "cancelled")
        result.append((week_key, payload, "week_cancel", (monday,)))

    return result


def _queue_tokens():
    """Pseudonym mapping from the private queue catalog, not a code constant."""
    cfg = provider_config()
    return {
        group: "Q" + hmac.new(
            cfg["state_key"].encode("utf-8"),
            group.encode("utf-8"), hashlib.sha256,
        ).hexdigest()[:24]
        for group in cfg["queue_catalog"]
    }


def _map_state_key(key, mapping):
    """Change only queue components of known checkpoint keys."""
    if not isinstance(key, str):
        return key
    match = re.fullmatch(r"((?:week:|reminder:)?\d{4}-\d{2}-\d{2}:)(.+)", key)
    if not match:
        return key
    prefix, queue = match.groups()
    suffix = ""
    if prefix.startswith("reminder:"):
        parts = queue.rsplit(":", 2)
        if len(parts) != 3 or not all(part.isdigit() for part in parts[1:]):
            return key
        queue, start, lead = parts
        suffix = f":{start}:{lead}"
    if queue not in mapping and queue.endswith(":view") and queue[:-5] in mapping:
        return prefix + mapping[queue[:-5]] + ":view"
    if queue in mapping:
        return prefix + mapping[queue] + suffix
    # Restore older checkpoints that pseudonymized only a composite ID's prefix.
    head, separator, tail = queue.partition(":")
    if separator and re.fullmatch(r"Q[0-9a-f]{24}", head) and head in mapping:
        return prefix + mapping[head] + ":" + tail + suffix
    return key


def _map_state_values(value, mapping):
    """Never replace short queue names inside dates, hashes or arbitrary text."""
    if isinstance(value, dict):
        return {
            _map_state_key(key, mapping): _map_state_values(item, mapping)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_map_state_values(item, mapping) for item in value]
    if isinstance(value, tuple):
        return [_map_state_values(item, mapping) for item in value]
    if isinstance(value, str):
        return mapping.get(value) or _map_state_key(value, mapping)
    return value


def _anonymize_state(key):
    return _map_state_key(key, _queue_tokens())


def _restore_state(serialized):
    """Compatibility helper for tests that supply a serialized checkpoint."""
    reverse = {token: group for group, token in _queue_tokens().items()}
    data = json.loads(serialized)
    return json.dumps(_map_state_values(data, reverse), ensure_ascii=False)


def state_read(path):
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    reverse = {token: group for group, token in _queue_tokens().items()}
    return _map_state_values(data, reverse)


def state_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    public = _map_state_values(data, _queue_tokens())
    raw = json.dumps(public, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    from scripts.state_crypto import MAX_CLEAR_BYTES
    size = len(raw.encode("utf-8")) + 1
    if size > MAX_CLEAR_BYTES:
        raise RuntimeError("Checkpoint exceeds safe storage size; administrator action required")
    if size >= MAX_CLEAR_BYTES * .8:
        LOG.warning("Checkpoint size: %d bytes (at least 80%% of safe limit)", size)
    temp.write_text(raw, encoding="utf-8")
    temp.replace(path)


def sound_for_change(origin, key, previous, current, now):
    """Compare only the part of the changed plan still relevant today in Kyiv."""
    today = now.date().isoformat()
    old = previous if isinstance(previous, dict) else {}
    if origin == "day_view":
        return key[:10] == today and upcoming_signature(now.date(), old.get("visible", []), now) != upcoming_signature(now.date(), current["visible"], now)
    if origin == "start_correction":
        return False
    if origin == "reminder":
        return key.split(":")[1] == today
    if origin == "official" and not any(current.get(field) or old.get(field) for field in ("start", "end")):
        return True
    if origin == "official" or (origin == "address" and key == "address:last_outage"):
        tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)

        def remaining_window(record):
            if record.get("status") != "active":
                return None
            if origin == "official":
                start, end = (datetime.fromisoformat(record[k]) if record.get(k) else None
                              for k in ("start", "end"))
            else:
                start, end = address_window(record)
            if start is None and end is None:
                return None
            left, right = max(start or now, now), min(end or tomorrow, tomorrow)
            return (left, right) if left < right else None

        return remaining_window(old) != remaining_window(current)
    if origin not in ("schedule", "resident_plan"):
        return True
    multi_day = origin == "resident_plan" or key.startswith("week:")
    if not multi_day and key.partition(":")[0] != today:
        return False

    def remaining(record):
        if multi_day:
            spans = record.get("days", {}).get(today, [])
        else:
            spans = record.get("spans", [])
        if origin == "resident_plan":
            extra = record.get("address_lines", {}).get(today)
            if extra:
                start, end = time_range(extra.split()[1])
                spans = [*(spans or []), (start, end, "address")]
        normalized = [(a, b, mode[0] if mode and not record.get("conditional") else "maybe")
                      for a, b, *mode in spans or ()]
        return upcoming_signature(now.date(), normalized, now)

    return remaining(old) != remaining(current)


def telegram_send(token, chat, text, deadline=None, *, sound_allowed=None, reminder_start=None):
    """Respect Telegram 429 RetryAfter; never send after reminder deadline.

    Telegram sendMessage has no idempotency key. A network timeout after
    delivery can cause a duplicate on retry; we do not claim exactly once.
    """
    from house_reliability import reminder_text
    from schedule_board import quiet
    for attempt in range(3):
        instant = datetime.now(KYIV)
        if deadline is not None and instant >= deadline:
            raise RuntimeError("Термін нагадування минув; застаріле повідомлення не надсилається")
        if reminder_start is not None:
            text = reminder_text(reminder_start, instant)
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data={"chat_id": chat, "text": text, "parse_mode": "HTML",
                      "disable_web_page_preview": "true",
                      "disable_notification": str(quiet(instant) or (sound_allowed is not None and not sound_allowed(instant))).lower()},
                timeout=20,
            )
        except requests.RequestException:
            raise RuntimeError("Немає зв'язку з Telegram; доставка невідома") from None
        try:
            body = response.json()
        except ValueError:
            raise RuntimeError(f"Некоректна відповідь Telegram HTTP {response.status_code}") from None
        if response.status_code == 200 and isinstance(body, dict) and body.get("ok") is True:
            result = body.get("result", {})
            if not isinstance(result, dict) or type(result.get("message_id")) is not int or result["message_id"] <= 0:
                raise RuntimeError("Telegram: результат доставки невідомий (немає message_id)")
            if reminder_start is not None and isinstance(result.get("date"), int):
                LOG.info("Telegram reminder accepted: %d seconds before outage",
                         int(reminder_start.timestamp()) - result["date"])
            return result.get("message_id")
        if not isinstance(body, dict):
            raise RuntimeError("Некоректна відповідь Telegram")
        migrated = (body.get("parameters") or {}).get("migrate_to_chat_id")
        if response.status_code == 400 and isinstance(migrated, int) and migrated < 0 and str(migrated) != str(chat):
            chat = migrated
            continue
        if response.status_code == 429:
            delay = (body.get("parameters") or {}).get("retry_after", 1)
            try:
                delay = max(1, int(delay))
            except (TypeError, ValueError):
                delay = 1
            if attempt < 2 and delay <= 12 and (
                deadline is None or datetime.now(KYIV) + timedelta(seconds=delay + 1) < deadline
            ):
                time.sleep(delay)
                continue
            raise RuntimeError(f"Telegram обмежив швидкість, повтор через {delay} с")
        raise RuntimeError(f"Telegram відхилив повідомлення: HTTP {response.status_code}")
    raise RuntimeError("Telegram: кількість повторів вичерпано")


async def get_schedule(group_ids=None, *, source=None):
    """Read official schedule using the private provider configuration."""
    from house_reliability import verified_house_queues
    from provider_transport import get_schedule as fetch_schedule
    config = provider_config()
    if group_ids is None:
        raise RuntimeError("Потрібно підтвердити черги за адресою")
    group_ids = verified_house_queues(group_ids)
    if source is None:
        source = await fetch_schedule(config)
    if not source.preset.time_zone:
        raise RuntimeError("Джерело не повернуло часові інтервали")
    # A partial all-white table cannot establish a cancellation.
    ranges = sorted(time_range(label) for label in source.preset.time_zone.values())
    boundary = 0
    for start, end in ranges:
        if start != boundary:
            raise RuntimeError("Часові інтервали оператора мають пропуск або перетин")
        boundary = end
    if boundary != 1440:
        raise RuntimeError("Часові інтервали оператора не охоплюють повну добу")
    missing = [
        group for group in group_ids
        if group not in source.preset.groups and (
            not source.fact or not any(
                group in day for day in source.fact.days.values()
            )
        )
    ]
    if missing:
        raise RuntimeError("Джерело не містить графіків підтверджених черг")
    LOG.info("Перевірено графіки підтверджених черг: %d", len(group_ids))
    return source, list(group_ids)


async def confirm_address_groups(identifiers, now):
    from house_reliability import verified_house_queues
    from power_config import confirmed_catalog
    from provider_transport import get_schedule as fetch_official

    try:
        return verified_house_queues(identifiers), None
    except ValueError:
        config = provider_config()
        prefix = config["queue_display_prefix"]
        if (config["adapter"] != "ajax_v1" or not prefix or not identifiers
                or len(identifiers) > 16 or any(
                    not isinstance(q, str) or not re.fullmatch(
                        re.escape(prefix) + r"[0-9]{1,3}\.[0-9]{1,2}", q)
                    for q in identifiers)):
            raise

    source = await fetch_official(config)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = source.fact.days.get(str(int(midnight.timestamp())), {}) if source.fact else {}
    if any(parse_verified(rows.get(q), source.preset.time_zone) is None for q in identifiers):
        raise ValueError("Official daily rows do not confirm address queues")
    token = confirmed_catalog.set(tuple(sorted(set(identifiers))))
    try:
        # Also validate the full 24-hour label axis before granting trust.
        await get_schedule(identifiers, source=source)
    except Exception:
        confirmed_catalog.reset(token)
        raise
    LOG.info("Address queues confirmed by current official daily rows")
    return verified_house_queues(identifiers), source


async def once():
    from power_config import confirmed_catalog
    token = confirmed_catalog.set(())
    try:
        return await _once()
    finally:
        confirmed_catalog.reset(token)


async def _once():
    """One-house notification run: urgent changes first, reminders only while timely."""
    from house_reliability import (
        due_reminders, house_queue_transition, parse_reminder_minutes,
        trim_state, verified_house_queues, cached_queue_is_fresh,
    )

    weekly_mode = os.getenv("WEEKLY_SCHEDULE_MODE", "off").strip().lower() or "off"
    if weekly_mode not in ("off", "combined", "separate"):
        raise ValueError("WEEKLY_SCHEDULE_MODE must be off, combined or separate")
    dry_run = os.getenv("DRY_RUN", "false").lower() == "true"
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not dry_run and (not token or not chat):
        raise RuntimeError("Відсутні TELEGRAM_BOT_TOKEN або TELEGRAM_CHAT_ID")

    # Validate the private configuration before touching any checkpoint.
    config = provider_config()
    path = Path(os.getenv("STATE_PATH", "data/state.json"))
    state = state_read(path)
    # Each cloned repository must ignore another home's notification history.
    # HMAC protects the address identity from straightforward dictionary guesses.
    identity = checkpoint_namespace(config, token, chat)
    if state.get("config:namespace") != identity:
        state = {"config:namespace": identity}

    chat = state.get("board:migrated_chat") or chat

    def persist():
        """Never mutate a real notification checkpoint during a dry run."""
        if not dry_run:
            state_write(path, state)

    now = datetime.now(KYIV)
    today = now.date()
    leads = parse_reminder_minutes(os.getenv("REMINDER_MINUTES", "0"))
    LOG.info("Нагадування, хв: %s", list(leads))
    trim_state(state, today)
    if weekly_mode != state.get("board:weekly_mode", "off"):
        state.pop("board:start_baseline", None)
        state["board:weekly_mode"] = weekly_mode
        if weekly_mode == "separate":
            state["board:weekly_activation"] = now.isoformat()
    persist()
    problems = []
    source_problems = []
    sent = 0
    # Production enables this only for the single 20-minute preparation window.
    timed = leads == (20,) and os.getenv("TIMED_GROUP_REMINDER") == "true" and not dry_run
    confirm_at = int(os.getenv("CONFIRM_REMINDER_AT") or 0)
    next_target = None
    reminder_starts = {}

    # Queue assignments come only from the official address response.
    identifiers = None
    house = None
    address_source = None
    rejected_groups = ()
    house_groups = None
    queue_change = None
    regional_scope = None
    from alerts import fetch_official_page
    announcements_enabled = os.getenv("ANNOUNCEMENTS_ENABLED", "true").lower() == "true"
    announcement_page = None
    private_address = address_json()
    if private_address:
        try:
            from alerts import fetch_address_status
            from event_scope import house_scope_from_secret
            regional_scope = house_scope_from_secret(private_address)
            if announcements_enabled and regional_scope is not None:
                house, announcement_page = await asyncio.gather(
                    fetch_address_status(private_address),
                    asyncio.to_thread(fetch_official_page),
                    return_exceptions=True,
                )
                if isinstance(house, BaseException):
                    error, house = house, None
                    raise error
            else:
                house = await fetch_address_status(private_address)
            identifiers = house.group_ids if house is not None else None
            try:
                house_groups, address_source = await confirm_address_groups(identifiers, now)
                if address_source is not None:
                    # Restore tokens which the installation's older catalog could not decode.
                    reverse = {token: group for group, token in _queue_tokens().items()}
                    state = _map_state_values(state, reverse)
            except ValueError:
                rejected_groups = identifiers or ()
                shapes = []
                for item in (identifiers or ()):
                    # No private IDs or free-form directory text in public logs.
                    words = re.findall(r"\d+|[^\W\d_]+|[^\w\s]", str(item).casefold())
                    allowed = {"gpv", "гпв", "черга", "група", "підчерга", ".", "-", "/", ":", ",", "(", ")"}
                    shapes.append(" ".join("N" if w.isdecimal() else w if w in allowed else "?" for w in words)[:60])
                LOG.warning("Address matched; queue validation: %s", shapes or "missing")
                raise
            # Keep newly learned IDs recoverable after restart without exposing them.
            if address_source is None:
                state.pop("house:queue_backup", None)
            elif ("house:queue_backup" not in state
                  or state.get("house:verified_groups") != list(house_groups)):
                from scripts.state_crypto import seal_checkpoint
                state["house:queue_backup"] = seal_checkpoint(
                    json.dumps({"groups": house_groups}).encode()
                ).decode("ascii")
            # One checkpoint per hour is sufficient to establish a bounded
            # fallback age without committing new state every five minutes.
            verified_hour = now.replace(minute=0, second=0, microsecond=0).isoformat()
            if (state.get("house:last_verified_at") != verified_hour
                    or state.get("house:verified_groups") != list(house_groups)):
                state["house:verified_groups"] = list(house_groups)
                state["house:last_verified_at"] = verified_hour
                persist()
            house_snapshot, queue_change = house_queue_transition(
                state, house_groups
            )
            # The old approval/hold mechanism is obsolete. The current
            # confirmed queues govern automatic tracking after migration.
            if "house:queue_hold" in state:
                state.pop("house:queue_hold", None)
                persist()
        except Exception as exc:
            LOG.warning("Не вдалося перевірити черги за адресою: %s",
                        type(exc).__name__)
            # Fail the run even if we can process schedules with a recent
            # verified queue. Otherwise an address-source outage looks healthy.
            source_problems.append("address_lookup")
            # An old or un-timestamped assignment is not safe indefinitely.
            cached = state.get("house:verified_groups", state.get("house:groups"))
            # A conflicting assignment overrides the old binding, even on later retries.
            if identifiers:
                state.pop("house:last_verified_at", None)
                persist()
            if not identifiers and cached and cached_queue_is_fresh(
                    state.get("house:last_verified_at"), now):
                try:
                    backup = state.get("house:queue_backup")
                    if backup:
                        from power_config import confirmed_catalog
                        from scripts.state_crypto import open_checkpoint
                        groups = json.loads(open_checkpoint(backup.encode("ascii")))["groups"]
                        confirmed_catalog.set(tuple(groups))
                        reverse = {token: group for group, token in _queue_tokens().items()}
                        state = _map_state_values(state, reverse)
                        cached = state["house:verified_groups"]
                    house_groups = verified_house_queues(cached)
                    LOG.warning("Тимчасово використовую перевірені черги з кешу")
                except (ValueError, RuntimeError, KeyError, TypeError, AttributeError):
                    house_groups = None
            else:
                LOG.warning("Підтвердження черги застаріле або відсутнє")
    elif state.get("house:queue_hold"):
        LOG.warning("Раніше чергу не підтверджено; потрібен секрет адреси")
        return


    address_ok = "address_lookup" not in source_problems
    pending = []
    seq = 0

    def enqueue(priority, key, value, message, origin, deadline=None, cursor=None):
        nonlocal seq
        pending.append((priority, seq, key, value, message, origin, deadline, cursor))
        seq += 1

    # Announce queue additions/removals exactly once; never pause the house.
    # A failed announcement leaves the old snapshot for the next check.
    if address_ok and house_groups is not None:
        if queue_change:
            enqueue(1, "house:groups", house_snapshot, queue_change, "queue_change")
        elif state.get("house:groups") != house_snapshot:
            state["house:groups"] = house_snapshot
            persist()

    # Official emergency and GAV announcements are prioritized.
    if (address_ok or regional_scope is not None) and announcements_enabled:
        try:
            from alerts import region_candidates
            if isinstance(announcement_page, BaseException):
                raise announcement_page
            if announcement_page is None:
                announcement_page = await asyncio.to_thread(fetch_official_page)
            events = region_candidates(
                announcement_page, state, now, scope=regional_scope
            )
            for post_id, key, value, message in events:
                if key.startswith("official:unresolved:"):
                    source_problems.append("ambiguous_official_incident")
                enqueue(0, key, value, message, "official", cursor=post_id)
            if not events and "official:last_id" in state:
                persist()
        except Exception as exc:
            LOG.warning("Офіційні оголошення недоступні: %s", type(exc).__name__)
            source_problems.append("official_feed")

    try:
        if house_groups is not None:
            if address_source is None:
                source, groups = await get_schedule(house_groups)
            else:
                source, groups = address_source, list(house_groups)
        else:
            source, groups = None, []
            # Probe the table independently. Never pick a row without a binding.
            if private_address and os.getenv("CHECK_SOURCE_HEALTH") == "true" and os.getenv("GITHUB_OUTPUT"):
                from provider_transport import get_schedule as probe
                raw = await probe(config)
                if not raw.fact or not raw.fact.days or not raw.preset.time_zone:
                    raise ValueError("Missing official daily table")
    except Exception as exc:
        LOG.error("Графік оператор недоступний: %s", type(exc).__name__)
        source_problems.append("provider_schedule")
        source, groups = None, []

    if source and source.fact is None and COMPACT_DAILY_SCHEDULE:
        source_problems.append("provider_schedule")
        source = None
    combine_address = address_ok and source is not None
    shared_daily = COMPACT_DAILY_SCHEDULE and len(house_groups or ()) == 1
    combined_home = weekly_mode == "combined" and len(house_groups or ()) == 1
    cache = state.get("board:cache", {})
    minute = now.hour * 60 + now.minute
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    from address_history import observe
    # Observation history is independent of schedule availability and notification delivery.
    history = observe(state, house, now)
    persist()
    address_record = state.get("address:last_outage")
    window = address_window(address_record)
    address_start_changed = False
    cached_assignment = not address_ok and bool(house_groups)
    warning = ""
    if cached_assignment:
        verified = datetime.fromisoformat(state["house:last_verified_at"]).astimezone(KYIV)
        warning = ("⚠️ Орієнтовний графік. Чергу будинку востаннє підтверджено "
                   + verified.strftime("%d.%m.%Y о %H-й годині") + ".")
    if house is not None:
        try:
            from alerts import address_decision
            for _channel, key, value, message in address_decision(
                    house, state, now):
                if key == "address:groups":
                    # Only house_queue_transition owns this state key.
                    continue
                if combined_home and key == "address:last_outage":
                    start, end = address_window(value)
                    old_start, old_end = window
                    if not old_start and not queue_change and start and end:
                        for a, b, mode in cached_board_spans(cache, house_groups[0], today):
                            if mode == "off" and a <= minute < b and midnight + timedelta(minutes=b) == end:
                                old_start, old_end = midnight + timedelta(minutes=a), end
                                break
                    address_start_changed = bool(start and old_start and end and old_end and not queue_change
                                                 and start != old_start and max(start, old_start) <= now < min(end, old_end))
                    if address_start_changed or (address_record and address_record.get("corrected_start")
                                                 and start and start == old_start and end and start <= now < end):
                        value["corrected_start"] = True
                    address_record = value
                    window = address_window(value)
                if combine_address and shared_daily and key == "address:last_outage":
                    window = address_window(value)
                    if all(window) and value.get("status") == "active":
                        old_event = state.get("address:last_outage") or {}
                        if not (old_event.get("category") and value.get("category") != old_event.get("category")
                                and address_window(old_event) == window):
                            message = None
                enqueue(4 if COMPACT_DAILY_SCHEDULE else 1, key, value, message, "address")
        except Exception as exc:
            LOG.warning("Адресні події недоступні: %s", type(exc).__name__)
            source_problems.append("address_events")

    if rejected_groups and source and source.fact:
        today_rows = source.fact.days.get(str(int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())), {})
        LOG.warning("Rejected address queues all in official daily table: %s",
                    all(group in today_rows for group in rejected_groups))

    # If an official emergency/GAV regime remains active, the daily GPV
    # cannot be presented as guaranteed operational at this moment.
    emergency_states = {
        key: value.get("status") if isinstance(value, dict) else value
        for key, value in state.items()
        if key.startswith(("official:status:emergency:",
                           "official:status:gav:",
                           "official:incident:emergency:",
                           "official:incident:gav:", "official:status:area:", "official:incident:area:"))
    }
    for item in pending:
        _priority, _seq, key, value, _message, origin, _deadline, _cursor = item
        if origin == "official" and key.startswith(
                ("official:status:emergency:", "official:status:gav:",
                 "official:incident:emergency:", "official:incident:gav:", "official:status:area:", "official:incident:area:")):
            emergency_states[key] = value.get("status")
    uncertain_gpv = any(x == "active" for x in emergency_states.values())
    # Area reports without an explicit regime cancellation do not prove an
    # outage indefinitely. After 12 hours retain the record but do not block
    # new verified schedule reminders on that evidence alone.
    area_keys = [k for k in emergency_states if ":area:" in k]
    for key in area_keys:
        value = next((item[3] for item in reversed(pending) if item[2] == key), state.get(key))
        try:
            published = datetime.fromisoformat(value["published"])
            if now - published > timedelta(hours=12):
                emergency_states[key] = "stale"
        except (KeyError, TypeError, ValueError):
            emergency_states[key] = "stale"
    uncertain_gpv = any(x == "active" for x in emergency_states.values())

    if source and (address_ok or cached_assignment):
        # Absence of an unpublished daily table is normal. A PUBLISHED
        # table containing unknown or incomplete slots is not: fail visibly
        # rather than silently treating a broken table as "nothing changed".
        if source.fact and source.preset:
            for stamp, daily_groups in list(source.fact.days.items()):
                try:
                    day = datetime.fromtimestamp(int(stamp), KYIV).date()
                except (TypeError, ValueError, OverflowError, OSError):
                    del source.fact.days[stamp]
                    source_problems.append("invalid_daily_timestamp")
                    continue
                if day not in (today, today + timedelta(days=1)):
                    continue
                for group in groups:
                    if group not in daily_groups:
                        source_problems.append("missing_daily_group")
                        LOG.warning("В опублікованій таблиці немає підтвердженої черги")
                    elif parse_verified(
                        daily_groups[group], source.preset.time_zone
                    ) is None:
                        source_problems.append("invalid_daily_fact")
                        LOG.warning("Опублікована добова таблиця пошкоджена")
        for group in groups:
            for key, payload, kind, parts in collect_notifications(
                    source, group, today, state, weekly_mode == "separate"):
                if cached_assignment and kind != "day":
                    continue
                if kind in ("week", "week_cancel") and weekly_mode != "separate":
                    continue
                if shared_daily and kind in ("day", "day_cancel"):
                    continue
                if kind == "week":
                    payload = (state.get("board:weekly_activation"), payload)
                digest = fingerprint(payload)
                old = state.get(key)
                certainty_changed = (
                    kind == "day" and isinstance(old, dict) and state_status(old) == "outages"
                    and bool(old.get("conditional")) != uncertain_gpv
                    and any(mode == "off" for _, _, mode in upcoming_spans(parts[0], parts[1], now))
                )
                if kind != "week" and state_digest(old) == digest and not certainty_changed:
                    continue
                previous_status = state_status(old)
                next_state = {
                    "digest": digest,
                    "status": "cancelled" if kind.endswith("_cancel") else "outages",
                }
                if kind == "day":
                    day, spans, updated = parts
                    old_spans = None
                    if isinstance(old, dict) and isinstance(old.get("spans"), list):
                        old_spans = [tuple(item) for item in old["spans"]]
                    new_visible = upcoming_spans(day, spans, now)
                    old_visible = upcoming_spans(day, old_spans, now)
                    next_state["spans"] = [list(span) for span in spans]
                    next_state["conditional"] = uncertain_gpv

                    # provider only published already-ended slots for today:
                    # do not announce an incident that is over.
                    if day == today and not new_visible and not old_visible:
                        next_state["status"] = "historical_only"
                        state[key] = next_state
                        persist()
                        continue

                    # A previous relevant outage was removed and the new
                    # GPV has nothing left for today: this is useful news.
                    if day == today and not new_visible and old_visible:
                        next_state["status"] = "cancelled"
                        message = cancellation_message(
                            day, group, updated, remaining_today=True
                        )
                        priority = 2
                    else:
                        # provider may edit only an already-ended time range.
                        # That is not a change to the remaining plan.
                        if (day == today and old_spans is not None and
                                upcoming_signature(day, old_spans, now) ==
                                upcoming_signature(day, spans, now) and
                                previous_status == "outages" and not certainty_changed):
                            state[key] = next_state
                            persist()
                            continue

                        event = ("resumed" if previous_status == "cancelled" else
                                 "changed" if previous_status == "outages" else "new")
                        late_now = newly_current_schedule_outage(
                            day, spans, old_spans, now
                        )
                        message = day_message(
                            day, group, new_visible, updated, event=event,
                            previous=old_visible, observed_at=now,
                            total_spans=spans,
                        )
                        priority = 1 if late_now else 2 if event == "changed" else 4
                elif kind == "day_cancel":
                    day, updated = parts
                    old_spans = (
                        [tuple(item) for item in old["spans"]]
                        if isinstance(old, dict) and isinstance(old.get("spans"), list)
                        else None
                    )
                    if day == today and old_spans is not None and not upcoming_spans(
                            day, old_spans, now):
                        next_state["status"] = "cancelled"
                        state[key] = next_state
                        persist()
                        continue
                    message = cancellation_message(
                        day, group, updated, remaining_today=day == today
                    )
                    priority = 2
                elif kind == "week":
                    monday, entries = parts
                    next_state, notify = weekly_notice(
                        entries, state.get("board:weekly_activation"), digest, old, now)
                    if not notify:
                        if next_state != old:
                            state[key] = next_state
                            persist()
                        continue
                    by_day = dict(entries)
                    label = group if len(groups) > 1 else None
                    days = (monday + timedelta(days=n) for n in range(7))
                    message = "\n\n".join(compact_forecast_day(day, by_day.get(day, ()), label, now)
                                           for day in days if day >= today)
                    priority = 7
                elif kind == "week_cancel":
                    message = weekly_cancellation_message(parts[0], group)
                    priority = 3
                else:
                    LOG.warning("Невідомий тип графіка: %s", kind)
                    continue
                if COMPACT_DAILY_SCHEDULE and kind in ("day", "day_cancel"):
                    visible = new_visible if next_state["status"] == "outages" else []
                    if (weekly_mode != "combined" and kind == "day" and not uncertain_gpv and len(groups) == 1
                            and previous_status not in ("outages", "cancelled")
                            and len(visible) == 1 and visible[0][2] == "off"):
                        start, end, _mode = visible[0]
                        midnight = datetime.combine(day, datetime.min.time(), KYIV)
                        interval = (midnight + timedelta(minutes=start), midnight + timedelta(minutes=end))
                        if interval == address_window(state.get("address:last_outage")):
                            state[key] = next_state
                            persist()
                            continue
                    message = compact_daily_message(
                        day, spans if kind == "day" else [],
                        group=group if len(groups) > 1 else None,
                        conditional=uncertain_gpv,
                    )
                    extra = extra_address_line(day, window, message) if window[1] and window[1] > now else ""
                    if extra:
                        message = insert_address_line(message, extra)
                    enqueue(priority, key, next_state, message, "schedule")
                elif message:
                    if house_groups is not None and len(house_groups) > 1:
                        message += (
                            f"\n⚠️ Для будинку {html.escape(operator_label())} вказує кілька черг. "
                            "Цей графік стосується лише зазначеної черги. "
                            "Розподіл квартир між чергами не підтверджено; "
                            f"для будинків зі складним живленням {html.escape(operator_label())} не гарантує прогноз."
                        )
                    if uncertain_gpv and kind in ("day", "week"):
                        message += (
                            f"\n⚠️ {html.escape(operator_label())} повідомляв про аварійний режим на цій території. "
                            "Поки він діє, погодинний графік може не діяти."
                        )
                    enqueue(priority, key, next_state, message, "schedule")

            # Exact lead-time reminders are independent of schedule-change notices.
            if uncertain_gpv or cached_assignment:
                continue
            for key, message, deadline in due_reminders(
                    source, group, datetime.now(KYIV), leads, state, parse_verified, catch_up=timed):
                day_key, _, suffix = key.removeprefix("reminder:").partition(":")
                start_minute = int(suffix.rsplit(":", 2)[1])
                planned = datetime.fromisoformat(day_key).replace(tzinfo=KYIV) + timedelta(minutes=start_minute)
                if (shared_daily or combined_home) and all(window) and window[0] < planned < window[1]:
                    continue
                if timed:
                    target = int((planned - GROUP_REMINDER_LEAD).timestamp())
                    if (confirm_at and target != confirm_at):
                        continue
                    if not confirm_at and time.time() < target:
                        next_target = target if next_target is None else min(next_target, target)
                        continue
                reminder_starts[key] = planned
                enqueue(5, key, {"sent": True}, message, "reminder", deadline)

    if combined_home and not shared_daily and address_ok and source and source.preset:
        group = house_groups[0]
        stamp = str(int(midnight.timestamp()))
        rows = source.fact.days.get(stamp, {}).get(group) if source.fact else None
        spans = parse_verified(rows, source.preset.time_zone)
        if spans is not None:
            baseline_key = "board:start_baseline"
            baseline = state.get(baseline_key)
            if baseline is None:
                baseline = {"date": today.isoformat(), "group": group,
                            "spans": cached_board_spans(cache, group, today)}
            record = {"date": today.isoformat(), "group": group, "spans": [list(slot) for slot in spans]}
            message = None
            if baseline.get("date") == record["date"] and baseline.get("group") == group:
                old = next((s for s in baseline["spans"] if s[0] <= minute < s[1]), None)
                active = next((s for s in record["spans"] if s[0] <= minute < s[1]), None)
                if old and active and old[0] != active[0] and old[2] == active[2] == "off" and not uncertain_gpv:
                    addr_start, addr_end = address_window(address_record)
                    covered = (address_record and address_record.get("corrected_start") and addr_start
                               and addr_start <= now < addr_end
                               and addr_end == midnight + timedelta(minutes=active[1]))
                    if not covered:
                        message = compact_daily_message(today, spans, conditional=uncertain_gpv)
                        extra = extra_address_line(today, window, message) if addr_end and addr_end > now else ""
                        message = "Уточнено час початку за графіком.\n" + message
                        if extra:
                            message = insert_address_line(message, extra)
            if state.get(baseline_key) != record:
                enqueue(2, baseline_key, record, message, "start_correction")

    shared_text = ""
    day_blocks = {}
    # A failed request is not evidence that a published date disappeared.
    preserve_board = source is None
    if shared_daily and source is not None:
        group = house_groups[0]
        labels = source.preset.time_zone if source and source.preset else {}
        tables = {datetime.fromtimestamp(int(stamp), KYIV).date(): groups
                  for stamp, groups in source.fact.days.items()} if source and source.fact else {}
        if not combine_address:
            window = (None, None)
        elif house is not None:
            from alerts import exact_provider_time
            window = (exact_provider_time(house.start_date), exact_provider_time(house.end_date))
            if not all(window):
                window = None, None
        for day in (today, today + timedelta(days=1)):
            rows = tables.get(day, {}).get(group)
            date_key = day.isoformat()
            key = f"{date_key}:{group}:view"
            old = state.get(key)
            if old is None:
                prior, tentative = saved_daily_plan(state, day, group, False)
                daily = state.get("board:daily", {})
                if daily.get("group") == group:
                    prior = daily.get("days", {}).get(date_key, prior)
                prior = [[a, b, "maybe" if tentative else mode] for a, b, mode in prior or ()]
                old = dict(status="full", visible=prior, tracked=bool(prior))
                former = address_window(state.get("address:last_outage"))
                old_extra = extra_address_line(day, former, compact_daily_message(day, prior))
                if (old_extra and former[1] > now and isinstance(state.get("address:last_outage"), dict)
                        and state["address:last_outage"].get("sent_separately")):
                    old["visible"] = sorted([*prior, [*time_range(old_extra.split()[1]), "off"]])
            if day in tables and group not in tables[day]:
                # An absent expected row is not an unpublished date or cancellation.
                block = compact_daily_message(day, old.get("spans", old.get("visible", [])),
                                              conditional=uncertain_gpv) if old.get("tracked") or old.get("spans") else schedule_date(day)
                confirmed = old.get("confirmed")
                block = ("⚠️ Дані підтвердженої черги недоступні." +
                         (" Перевірено " + confirmed if confirmed else "") + "\n" + block)
                extra = extra_address_line(day, window, block) if all(window) and window[1] > now else ""
                if extra:
                    block = insert_address_line(block, extra)
                day_blocks[day] = block
                continue
            record, block, message = current_day_view(day, rows, labels, window, now, uncertain_gpv, old, history)
            if (message and combine_address and address_record and address_record.get("sent_separately")
                    and address_window(address_record) == window and all(window)
                    and record["spans"] == old.get("spans", []) and record["address_line"]):
                # The separate address alert already covered this change.
                message = None
            if cached_assignment and not record["spans"]:
                # Do not consume a cancellation before confirming the house.
                continue
            if (message and old.get("status") == record["status"] and address_record
                    and old.get("address_line") == record["address_line"]
                    and address_record.get("corrected_start") and all(window)
                    and window[0] <= now < window[1] and day == today
                    and upcoming_signature(day, old.get("visible", []), now)
                    == upcoming_signature(day, record["visible"], now)):
                message = None
            day_blocks[day] = block
            if record != state.get(key):
                enqueue(2, key, record, message, "day_view")
        shared_text = "\n\n".join(filter(None, day_blocks.values()))

    if private_address and os.getenv("CHECK_SOURCE_HEALTH") == "true":
        unavailable = not address_ok and source is None
        previous_health = state.get("source:resident_health")
        # Send one notice on entering degraded state. Official territorial announcements
        # still have their own delivery history. No claim of physical power.
        if unavailable and previous_health != "unavailable":
            enqueue(1, "source:resident_health", "unavailable",
                    "⚠️ Офіційні адресні дані та графік тимчасово недоступні. "
                    "Бот продовжує перевірку. Наявність електроенергії не підтверджено.",
                    "source_health")
        elif not unavailable and previous_health == "unavailable" and address_ok and source is not None:
            enqueue(1, "source:resident_health", "available", None, "source_health")

    # Preserve order among official announcements (e.g. start then cancel).
    # A failed send must not advance the official feed checkpoint.
    pending.sort(key=lambda item: (item[0], item[5] == "address", item[1]))
    delivered_schedule_keys = set()
    official_failed = False
    last_send = 0.0
    for _priority, _seq, key, value, message, origin, deadline, cursor in pending:
        if origin == "official" and official_failed:
            continue
        if key == "official:last_id" and origin == "official":
            state[key] = value
            persist()
            continue
        if COMPACT_DAILY_SCHEDULE and origin == "address" and key == "address:last_outage" and message and value.get("status") == "active":
            start, _end = address_window(value)
            date_key = max(start, now).date().isoformat() if start else ""
            same_run = bool(house_groups) and all(
                f"{date_key}:{group}" in delivered_schedule_keys for group in house_groups)
            covered = state.get("address:later_schedules", [])
            newer_schedule = bool(house_groups) and all(
                f"{date_key}:{group}" in covered for group in house_groups)
            old = None if same_run or newer_schedule else state.get(key)
            same_day_sent = same_run and start and _end and start.date() == (_end - timedelta(microseconds=1)).date()
            if not combine_address:
                message = "За адресою\n" + compact_address_message(value, now) + "\n" + message
            elif same_day_sent or address_already_announced(value, old, state, house_groups, now, uncertain_gpv):
                message = None
            else:
                message = address_notice_with_schedule(value, now, source, house_groups, uncertain_gpv, state)
        if message and warning and origin in ("day_view", "schedule"):
            message = warning + "\n" + message
        if not message:
            state[key] = value
            persist()
            continue
        if deadline is not None and datetime.now(KYIV) >= deadline:
            LOG.info("Пропущено прострочене нагадування: %s", _anonymize_state(key))
            continue
        # Limit to under 20 outgoing Telegram messages per minute in this chat.
        delay = 3.1 - (time.monotonic() - last_send) if last_send else 0
        if delay > 0:
            time.sleep(delay)
        if deadline is not None and datetime.now(KYIV) >= deadline:
            LOG.info("Пропущено прострочене нагадування: %s", _anonymize_state(key))
            continue
        try:
            if dry_run:
                LOG.info("DRY-RUN: сформовано сповіщення %s; Telegram не викликано", _anonymize_state(key))
            else:
                def sound_allowed(instant):
                    return sound_for_change(origin, key, state.get(key), value, instant)

                if key in reminder_starts:
                    if timed and confirm_at:
                        await asyncio.sleep(max(0, confirm_at - time.time()))
                    telegram_send(token, chat, message, deadline=deadline, sound_allowed=sound_allowed,
                                  reminder_start=reminder_starts[key])
                else:
                    telegram_send(token, chat, message, deadline=deadline, sound_allowed=sound_allowed)
        except Exception as exc:
            if origin == "official":
                official_failed = True
            LOG.error("Помилка доставки (%s): %s", origin, type(exc).__name__)
            problems.append(origin)
            continue
        if origin == "schedule":
            delivered_schedule_keys.add(key)
            if key[:10] in (today.isoformat(), (today + timedelta(days=1)).isoformat()):
                covered = [k for k in state.get("address:later_schedules", []) if k[:10] >= today.isoformat()]
                state["address:later_schedules"] = sorted(set(covered + [key]))
        elif origin == "address" and key == "address:last_outage":
            state["address:later_schedules"] = []
            if not combine_address:
                value["sent_separately"] = True
        last_send = time.monotonic()
        if origin == "official":
            state["official:last_id"] = max(
                int(state.get("official:last_id", 0)), int(cursor)
            )
            # One record per delivered announcement, not merely a status
            # shared between all incidents of the same regional type.
            state[f"official:event:{cursor}"] = value
        state[key] = value
        persist()
        sent += 1
        LOG.info("%s: %s", "DRY-RUN" if dry_run else "Надіслано", _anonymize_state(key))

    LOG.info("%s: %d; помилок доставки: %d",
             "Сповіщень, які були б надіслані" if dry_run else "Нових сповіщень",
             sent, len(problems))
    pin_enabled = os.getenv("TELEGRAM_SCHEDULE_BOARD") == "true"
    now_enabled = os.getenv("NOW_COMMAND_ENABLED", "false") == "true"
    menus_enabled = os.getenv("PERSONAL_SUBSCRIPTIONS_ENABLED") == "true"
    if not dry_run and (pin_enabled or now_enabled or menus_enabled):
        from schedule_board import APIError, api, answer_commands, build_board, quiet, update_pin
        configured_chat = str(chat)
        def call(method, **params):
            nonlocal chat
            group_request = str(params.get("chat_id")) in (configured_chat, str(chat))
            if group_request:
                params["chat_id"] = chat
            try:
                return api(token, method, **params)
            except APIError as exc:
                if not (group_request and exc.code == 400 and isinstance(exc.migrated, int) and exc.migrated < 0 and str(exc.migrated) != str(chat)):
                    raise
                chat = str(exc.migrated)
                state["board:migrated_chat"] = chat
                persist()
                LOG.info("Telegram migration confirmed")
                params["chat_id"] = chat
                return api(token, method, **params)
        def send_board(target, text, *, silent=False):
            result = call("sendMessage", chat_id=target, text=text, parse_mode="HTML",
                          disable_notification=silent or quiet(datetime.now(KYIV)))
            return result["message_id"]

        owner = token.partition(":")[0]
        if state.get("board:owner") != owner:
            for name in ("board:pin", "board:offset", "board:username"):
                state.pop(name, None)
            state["board:owner"] = owner
        cache = state.setdefault("board:cache", {})
        board = shared_text if shared_daily and not combined_home else build_board(cache, source, house_groups, now, uncertain_gpv, house,
                            "address_lookup" not in source_problems, parse_verified, compact_daily_message,
                            include_week=weekly_mode == "combined", history=state, address_times=window, day_blocks=day_blocks if shared_daily else None)
        has_pin = bool(state.get("board:pin", {}).get("id"))
        if preserve_board:
            # Rebuild only dated blocks for this binding. Never imply restoration.
            saved_blocks = []
            last_groups = house_groups or state.get("house:verified_groups") or ()
            for day in (today, today + timedelta(days=1)):
                for group in last_groups:
                    prior = state.get(f"{day.isoformat()}:{group}:view", {})
                    if prior.get("spans") and prior.get("status") == "full" and prior.get("confirmed"):
                        saved_blocks.append("Перевірено " + prior["confirmed"] + "\n" +
                                       compact_daily_message(day, prior["spans"]))
            from address_history import day_entries
            for day in (today, today + timedelta(days=1)):
                entries = day_entries(history, day, now)
                if entries:
                    block = schedule_date(day)
                    for _, _, line in entries:
                        block = insert_address_line(block, line)
                    saved_blocks.append("За адресою (останні опубліковані дані)\n" + block)
            reason = ("⚠️ Добовий графік недоступний." if house_groups else
                      "⚠️ Чергу будинку не підтверджено. Графік недоступний.")
            board = "\n\n".join([reason, *saved_blocks])
        if warning and not board and has_pin:
            board = "Підтверджених інтервалів для будинку немає. Зміни потребують перевірки."
        if warning and board:
            board = warning + "\n" + board
        if shared_daily and not board and has_pin and not cached_assignment:
            board = "Опублікованих інтервалів відключень немає."
        mirror_enabled = os.getenv("UNOFFICIAL_FALLBACK_ENABLED") == "true"
        pin_text = board
        if ((config.get("official_reserve_url") or mirror_enabled)
                and "provider_schedule" in source_problems and house_groups):
            try:
                from optional_schedules import reserve_view
                from source_registry import reserve_settings
                fallback = await reserve_view(reserve_settings(config), house_groups, now, mirror_enabled)
                if fallback:
                    if "address_lookup" in source_problems:
                        fallback += "\nЧерга будинку за останньою успішною перевіркою."
                    board += "\n\n" + fallback
                    # Reserve remains explicitly labelled, never participates in
                    # official notifications, cancellation or reminders.
                    pin_text = board
            except Exception as exc:
                LOG.warning("Резервний графік недоступний: %s", type(exc).__name__)
        persist()
        pin_result = "unknown"
        actions = ([update_pin] if pin_enabled and (not preserve_board or has_pin) and pin_text and "day_view" not in problems else []) + ([answer_commands] if now_enabled or menus_enabled else [])
        if cached_assignment and not board:
            board = "Чергу будинку не підтверджено. Актуальний графік недоступний."
        board = board or "Підтверджений графік недоступний"
        for action in actions:
            try:
                if action is answer_commands and menus_enabled:
                    from optional_schedules import notify_subscriptions, subscription_command, subscription_homes
                    homes = subscription_homes(config, chat)
                    def menu(msg, callback):
                        subscription_command(msg, homes, state, call, send_board, persist, callback)
                    answer_commands(state, board, chat, call, send_board, persist, menu=menu, now_enabled=now_enabled)
                    await notify_subscriptions(homes, state, call, send_board, persist,
                                               config["address"], house_groups if house is not None else None,
                                               source, now, uncertain_gpv, week=weekly_mode)
                elif action is update_pin:
                    update_pin(state, pin_text, chat, call, partial(send_board, silent=True), persist)
                else:
                    answer_commands(state, board, chat, call, send_board, persist)
                if action is update_pin:
                    pin_result = "ok"
            except RuntimeError as exc:
                LOG.warning("Telegram %s: %s", action.__name__, exc)
                if action is answer_commands:
                    problems.append("now_commands")
                else:
                    pin_result = "failed"
        output = os.getenv("GITHUB_OUTPUT")
        if output:
            with open(output, "a", encoding="utf-8") as report:
                print(f"pin_health={pin_result}", file=report)
    if private_address and os.getenv("CHECK_SOURCE_HEALTH") == "true" and os.getenv("GITHUB_OUTPUT"):
        failures = {
            "directory": house is None,
            "assignment": not address_ok and house is not None,
            "daily": any(p in source_problems for p in
                         ("provider_schedule", "invalid_daily_fact", "invalid_daily_timestamp", "missing_daily_group")),
            "feed": "official_feed" in source_problems,
        }
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as report:
            for name, failed in failures.items():
                if failed:
                    print(name + "=failed", file=report)
            print("assessed=yes", file=report)
    if "address_lookup" in source_problems and os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as report:
            print("address_lookup=failed", file=report)
    if next_target is not None and os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as report:
            print(f"reminder_at={next_target}", file=report)
    if problems:
        raise RuntimeError(f"Помилки Telegram: {len(problems)}; успішні події збережено")
    if source_problems:
        # The workflow must not appear healthy while an enabled official
        # source is silently failing. Valid other notices were processed.
        raise RuntimeError(
            "Неповна перевірка офіційних джерел: " + ", ".join(source_problems)
        )



def wait_for_reminder(target, job_start):
    # The job has eight minutes. Reserve 90 seconds for source reads, delivery and state.
    now = time.time()
    if max(target, now) > job_start + 480 - 150 or now >= target + GROUP_REMINDER_LEAD.total_seconds():
        LOG.info("Deferred reminder skipped: outside run budget or delivery window")
        return False
    # Reload history and recheck the operator shortly before the send boundary.
    time.sleep(max(0, target - now - 12))
    return True


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if "--wait-for-reminder" in sys.argv:
        if wait_for_reminder(int(os.environ["CONFIRM_REMINDER_AT"]), int(os.environ["CHECK_JOB_STARTED"])):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as report:
                print("ready=true", file=report)
            with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as environment:
                print(f"CONFIRM_REMINDER_AT={int(os.environ['CONFIRM_REMINDER_AT'])}", file=environment)
        return
    single = "--once" in sys.argv
    delay = max(60, int(os.getenv("POLL_INTERVAL_SECONDS", "300")))
    while True:
        try:
            asyncio.run(once())
        except Exception as ex:
            LOG.error("Проверка не выполнена: %s", type(ex).__name__)
            LOG.error("%s", str(ex))
            if single:
                sys.exit(1)
        if single:
            return
        time.sleep(delay)


if __name__ == "__main__":
    main()
