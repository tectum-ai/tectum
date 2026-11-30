"""When a client says it expects the host: cron-like windows with a time zone.

Information only. The arbiter shows the next one; it reserves nothing.

A window is ``{cron: "35 9 * * 1-5", tz: "America/New_York", label: "Morning research"}``.
The five fields are minute, hour, day of month, month, day of week (0 or 7 = Sunday),
each ``*``, a number, ``a-b``, ``a,b,c`` or ``*/n`` (also ``a-b/n``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


class BadSchedule(ValueError):
    pass


def _field(text: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        body, _, step_text = part.partition("/")
        try:
            step = int(step_text) if step_text else 1
            if body == "*":
                first, last = low, high
            elif "-" in body:
                a, b = body.split("-", 1)
                first, last = int(a), int(b)
            else:
                first = last = int(body)
                if step_text:
                    last = high
        except ValueError:
            raise BadSchedule(f"cannot read {part!r}") from None
        if step < 1 or not low <= first <= last <= high:
            raise BadSchedule(f"{part!r} is outside {low}-{high}")
        values.update(range(first, last + 1, step))
    return frozenset(values)


def parse(cron: str) -> tuple[frozenset[int], ...]:
    parts = cron.split()
    if len(parts) != 5:
        raise BadSchedule("a schedule has five fields: minute hour day month weekday")
    fields = [_field(p, lo, hi) for p, (lo, hi) in zip(parts, _RANGES)]
    weekdays = frozenset(0 if d == 7 else d for d in fields[4])   # 7 is Sunday too
    return (*fields[:4], weekdays)


def next_time(cron: str, tz: str, after: datetime) -> datetime:
    """The first matching minute strictly after `after`, as an aware time in `tz`.
    Raises BadSchedule for an unreadable schedule, an unknown zone, or one that never comes."""
    minutes, hours, days, months, weekdays = parse(cron)
    try:
        zone = ZoneInfo(tz or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        raise BadSchedule(f"unknown time zone {tz!r}") from None
    local = after.astimezone(zone).replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = local.date()
    for _ in range(366 * 5):   # far enough for "29 February"
        # cron's weekday: Sunday = 0; Python's isoweekday: Sunday = 7
        if day.month in months and day.day in days and day.isoweekday() % 7 in weekdays:
            for hour in sorted(hours):
                for minute in sorted(minutes):
                    candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
                    if candidate >= local:
                        return candidate
        day += timedelta(days=1)
        local = datetime(day.year, day.month, day.day, tzinfo=zone)
    raise BadSchedule("the schedule never comes")


def upcoming(clients: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
    """The next window of every client that declared one, soonest first.
    `clients` maps a client name to its windows. A window that cannot be read is listed
    with `error` instead of a time, so a typo is seen and not silently dropped."""
    now = now or datetime.now(timezone.utc)
    out: list[dict[str, Any]] = []
    for client, windows in clients.items():
        for window in windows or ():
            label = str(window.get("label") or client)
            tz = str(window.get("tz") or "UTC")
            entry: dict[str, Any] = {"client": client, "label": label, "cron": window.get("cron"), "tz": tz}
            try:
                at = next_time(str(window.get("cron") or ""), tz, now)
            except BadSchedule as exc:
                entry["error"] = str(exc)
            else:
                entry.update(
                    next_at=at.astimezone(timezone.utc).isoformat(),
                    in_s=max(0, round((at - now).total_seconds())),
                    # "Morning research due at 09:35 EST", ready for a status page
                    message=f"{label} due at {at:%H:%M} {at.tzname() or tz}",
                )
            out.append(entry)
    return sorted(out, key=lambda e: (e.get("in_s") is None, e.get("in_s") or 0, e["client"]))
