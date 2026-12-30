"""Bounded address observations; no voltage claims and no raw address data."""
from datetime import timedelta

def observe(state, house, now):
    from alerts import address_event, exact_provider_time
    old = state.get("address:history", [])
    rows = [dict(x) for x in old if isinstance(x, dict)]
    # Seed from legacy observation, never invent past events.
    legacy = state.get("address:last_outage")
    if not rows and isinstance(legacy, dict) and legacy.get("start") and legacy.get("end"):
        rows.append({k: legacy.get(k) for k in ("start", "end", "category")} |
                    {"status": "missing", "versions": [], "first_seen": None, "last_seen": None})
    # Preserve any last observation during a source failure; don't infer disappearance.
    if house is not None:
        entries = getattr(house, "events", None)
        if entries is None:
            entries = [house]
        seen = set()
        for entry in entries:
            try:
                e = address_event(entry)
            except ValueError:
                continue
            if not e:
                continue
            start, end = exact_provider_time(e["start"]), exact_provider_time(e["end"])
            if not start or not end or end <= start:
                continue
            ident = start.isoformat()
            seen.add(ident)
            row = next((r for r in rows if (t := exact_provider_time(r.get("start"))) and t.isoformat() == ident), None)
            if row is None:
                # Same end + overlapping bounds in a single current record can be a start revision.
                previous = [r for r in rows if r.get("status") == "observed"
                            and exact_provider_time(r.get("end")) == end
                            and (t := exact_provider_time(r.get("start"))) and max(t, start) < end]
                if len(entries) == 1 and len(previous) == 1:
                    row = previous[0]
                else:
                    row = {"first_seen": now.isoformat(), "versions": []}
                    rows.append(row)
            new = {k: e[k] for k in ("start", "end", "category")}
            if any(row.get(k) != v for k, v in new.items()) and row.get("start"):
                row["versions"] = (row.get("versions", []) + [
                    {k: row.get(k) for k in ("start", "end", "category", "last_seen")}
                ])[-8:]
            row.update(new, status="observed" if end > now else "elapsed",
                       last_seen=now.isoformat())
        for row in rows:
            start, end = exact_provider_time(row.get("start")), exact_provider_time(row.get("end"))
            if start and start.isoformat() not in seen and row.get("status") == "observed":
                row["status"] = "elapsed" if end and end <= now else "missing"
    cutoff = now.date() - timedelta(days=7)
    rows = [r for r in rows if (end := exact_provider_time(r.get("end"))) and end.date() >= cutoff]
    # Keep recent versions of the bounded address history, not a full raw archive.
    rows.sort(key=lambda r: exact_provider_time(r.get("start")) or now)
    state["address:history"] = rows[-200:]
    return state["address:history"]

def day_entries(rows, day, now):
    from alerts import exact_provider_time
    from bot import extra_address_line
    result = []
    for row in rows:
        start, end = exact_provider_time(row.get("start")), exact_provider_time(row.get("end"))
        if not start or not end or start >= end:
            continue
        if row.get("status") == "missing" and start > now:
            continue
        line = extra_address_line(day, (start, end), "")
        if not line:
            continue
        if row.get("status") == "missing":
            line = line.replace(" (окреме повідомлення)", " (окреме повідомлення; знято з джерела)")
        elif end <= now:
            line = line.replace(" (окреме повідомлення)", " (окреме повідомлення; оголошений час минув)")
        result.append((start, end, line))
    return result
