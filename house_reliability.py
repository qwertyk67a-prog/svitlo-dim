"""Reliability guards for ONE configured house and ONE Telegram destination.

No address or Telegram credentials are kept in this module.
Daily confirmations come only from a fully parsed provider fact table.
GitHub Actions cannot guarantee a five-minute warning deadline.
"""
from __future__ import annotations

import hashlib
import html
import re
import secrets
from datetime import datetime, timedelta, time as dt_time
from zoneinfo import ZoneInfo
from power_config import official_site, operator_label

KYIV = ZoneInfo("Europe/Kyiv")
ALLOWED = (5, 15, 17, 20, 30, 60)
GRACE_SECONDS = 360


def parse_reminder_minutes(raw: str | None) -> tuple[int, ...]:
    """Default OFF; permit multiple opt-in lead times only when explicit."""
    if not raw or not str(raw).strip() or str(raw).strip() == "0":
        return ()
    parts = [p.strip() for p in str(raw).split(",")]
    if not parts or any(not re.fullmatch(r"\d{1,2}", p) for p in parts):
        raise ValueError("REMINDER_MINUTES: дозволено лише 0 або 5,15,17,20,30,60")
    values = [int(p) for p in parts]
    if any(x not in ALLOWED for x in values):
        raise ValueError("REMINDER_MINUTES: дозволено лише 0 або 5,15,17,20,30,60")
    return tuple(sorted(set(values), reverse=True))


def reminder_text(outage_start: datetime, now: datetime) -> str:
    remaining = max(1, int((outage_start - now).total_seconds() // 60))
    return f"⏰ до відключення ≈ {remaining} хв."


def due_reminders(source, group: str, now: datetime, choices: tuple[int, ...],
                  state: dict, parse_verified, *, catch_up=False) -> list[tuple[str, str, datetime]]:
    """Best-effort notices up to six minutes after their nominal due time.

    No weekly forecasts, unknown slots or possible ('maybe') outages.
    The source must contain complete current daily GPV facts.
    """
    if not choices or not source or not source.fact or not source.preset:
        return []
    labels = source.preset.time_zone
    today = now.astimezone(KYIV).date()
    emitted = []
    tables = {datetime.fromtimestamp(int(stamp), KYIV).date(): rows
              for stamp, rows in source.fact.days.items()}
    for day, groups in tables.items():
        if day not in (today, today + timedelta(days=1)):
            continue
        spans = parse_verified(groups.get(group), labels)
        if spans is None:
            continue
        for start_minutes, _end_minutes, mode in spans:
            if mode != "off" or not 0 <= start_minutes < 1440:
                continue
            if start_minutes == 0:
                previous = tables.get(day - timedelta(days=1), {}).get(group)
                prior_spans = parse_verified(previous, labels) if previous is not None else ()
                if any(end == 1440 and status == "off" for _, end, status in prior_spans or ()):
                    continue
            outage_start = datetime.combine(day, dt_time(0, 0), tzinfo=KYIV)
            outage_start += timedelta(minutes=start_minutes)
            for lead in choices:
                due = outage_start - timedelta(minutes=lead)
                deadline = outage_start if catch_up else min(due + timedelta(seconds=GRACE_SECONDS), outage_start)
                if not due <= now < deadline:
                    continue
                key = (f"reminder:{day.isoformat()}:{group}:"
                       f"{start_minutes}:{lead}")
                if key in state:
                    continue
                text = reminder_text(outage_start, now)
                emitted.append((key, text, deadline))
    return sorted(emitted, key=lambda x: x[2])


def queue_label(group: str) -> str:
    """Use the private display prefix; never guess a company's group format."""
    from power_config import confirmed_catalog, provider_config
    if group in confirmed_catalog.get():
        return group
    prefix = provider_config()["queue_display_prefix"]
    return group.removeprefix(prefix) if prefix else group


def verified_house_queues(raw) -> tuple[str, ...]:
    """Accept only explicit, recognized provider queue identifiers.

    Empty/malformed data never imply an actual queue removal.
    """
    if not isinstance(raw, (list, tuple, set)) or not raw:
        raise ValueError("Оператор не підтвердив черги будинку")
    from power_config import provider_config
    catalog = set(provider_config()["queue_catalog"])
    if any(not isinstance(group, str) or group not in catalog for group in raw):
        raise ValueError("Оператор повернув непідтверджену чергу")
    return tuple(sorted(set(raw)))


def house_queue_transition(state: dict, groups: tuple[str, ...],
                           default_group: str | None = None) -> tuple[list[str], str | None]:
    """Compare verified queue sets and construct one Ukrainian change notice.

    Do NOT update state before successful sending. The caller persists
    'house:groups' after delivery, so a failed notification is retried.
    Old blocking house:queue_hold state is migrated on successful lookup.
    """
    current = verified_house_queues(groups)
    previous = state.get("house:groups")
    has_previous = isinstance(previous, list) and bool(previous)
    retired = False
    if has_previous:
        # A catalog change can leave opaque historical queue IDs in the checkpoint.
        # Only today's provider assignment must pass current-catalog validation.
        from power_config import provider_config
        catalog = set(provider_config()["queue_catalog"])
        retired = any(isinstance(group, str) and group not in catalog for group in previous)
        previous = tuple(group for group in previous if isinstance(group, str) and group in catalog)
    else:
        # A fresh installation has no verified previous queue.
        # Never imply a change from a hard-coded or manually suggested queue.
        # default_group is retained only for compatibility with old callers.
        previous = current

    prior = set(previous)
    live = set(current)
    added = sorted(live - prior)
    removed = sorted(prior - live)
    if not added and not removed and not retired:
        return list(current), None

    lines = ["🔄 <b>Змінилися коди графіка за адресою</b>"]
    if added:
        lines.append("Додано: " + ", ".join(html.escape(x) for x in added))
    if removed:
        lines.append("Вилучено: " + ", ".join(html.escape(x) for x in removed))
    if retired:
        lines.append("Попередній код не розпізнано.")
    lines.extend((
        "Коди в адресному записі: " + ", ".join(html.escape(x) for x in current),
        "Бот продовжує перевіряти графік за цими кодами.",
        f'<a href="{html.escape(official_site(), quote=True)}">Джерело: {html.escape(operator_label())}</a>',
    ))
    return list(current), "\n".join(lines)



def cached_queue_is_fresh(record, now: datetime, max_hours: int = 24) -> bool:
    """Only previously time-stamped verified queues may be used after a lookup failure.

    An unknown or malformed legacy timestamp is not proof of freshness.
    Timestamps must be timezone-aware and must not lie in the future.
    """
    if not isinstance(record, str) or not record:
        return False
    try:
        verified_at = datetime.fromisoformat(record)
        if verified_at.tzinfo is None or verified_at.utcoffset() is None:
            return False
        age = now - verified_at
        return timedelta(0) <= age <= timedelta(hours=max_hours)
    except (TypeError, ValueError, OverflowError):
        return False


def trim_state(state: dict, today) -> int:
    """Keep existing deduplication state bounded without deleting live keys."""
    before = len(state)
    for key in list(state):
        if key.startswith("official:event:"):
            record = state.get(key)
            if not isinstance(record, dict):
                state.pop(key, None)
                continue
            try:
                published = datetime.fromisoformat(record["published"]).date()
            except (KeyError, TypeError, ValueError):
                state.pop(key, None)
                continue
            if published < today - timedelta(days=21):
                state.pop(key, None)
            continue
        if key.startswith(("official:incident:", "official:unresolved:")):
            # Retain unresolved active events until an official closure.
            # Remove old closed incidents to keep the checkpoint bounded.
            record = state.get(key)
            if isinstance(record, dict) and record.get("status") != "active":
                try:
                    published = datetime.fromisoformat(record["published"]).date()
                except (KeyError, TypeError, ValueError):
                    continue  # Malformed records need explicit review.
                if published < today - timedelta(days=21):
                    state.pop(key, None)
            continue
        date_text = None
        if key.startswith(("reminder:", "week:")):
            parts = key.split(":")
            date_text = parts[1] if len(parts) > 1 else None
        elif re.match(r"^\d{4}-\d{2}-\d{2}:", key):
            date_text = key.split(":")[0]
        if not date_text:
            continue
        try:
            day = datetime.strptime(date_text, "%Y-%m-%d").date()
        except ValueError:
            continue
        if day < today - timedelta(days=21):
            state.pop(key, None)
    return before - len(state)
