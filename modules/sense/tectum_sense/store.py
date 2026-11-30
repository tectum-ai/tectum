"""SQL for the sense module: write events, query them, count them, expire them."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Sequence

from psycopg.rows import dict_row

from .parser import SEVERITIES, SEVERITY_RANK, Event

_INSERT = (
    "INSERT INTO tectum_sense.events (received_at, event_time, origin, source_addr, host, app, "
    "subsystem, severity, severity_num, facility, event_key, src_addr, dst_addr, message, raw) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_COLUMNS = ("id, event_time, received_at, origin, source_addr, host, app, subsystem, severity, "
            "severity_num, facility, event_key, src_addr, dst_addr, message")


def at_least(severity: str) -> list[str]:
    """Severity names at or above the given one."""
    floor = SEVERITY_RANK[severity]
    return [name for name in SEVERITIES if SEVERITY_RANK[name] >= floor]


async def insert_events(pool, events: Sequence[Event]) -> int:
    if not events:
        return 0
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(_INSERT, [e.row() for e in events])
    return len(events)


def _event(row: dict[str, Any], with_raw: bool = False) -> dict[str, Any]:
    for key in ("event_time", "received_at"):
        row[key] = row[key].isoformat()
    return row


def _filters(*, since: datetime | None, until: datetime | None, severities: list[str] | None,
             host: str | None, subsystem: str | None, q: str | None) -> tuple[str, dict[str, Any]]:
    where = ["true"]
    params: dict[str, Any] = {}
    if since is not None:
        where.append("event_time >= %(since)s"); params["since"] = since
    if until is not None:
        where.append("event_time < %(until)s"); params["until"] = until
    if severities:
        where.append("severity = ANY(%(severities)s)"); params["severities"] = severities
    if host:
        where.append("host = %(host)s"); params["host"] = host
    if subsystem:
        where.append("subsystem = %(subsystem)s"); params["subsystem"] = subsystem
    if q:
        where.append("search_tsv @@ websearch_to_tsquery('simple', %(q)s)"); params["q"] = q
    return " AND ".join(where), params


async def search(pool, *, since: datetime | None = None, until: datetime | None = None,
                 severities: list[str] | None = None, host: str | None = None,
                 subsystem: str | None = None, q: str | None = None, limit: int = 100,
                 before_id: int | None = None, with_raw: bool = False) -> dict[str, Any]:
    """Newest first. Page with ``before_id`` = the ``next_before_id`` of the previous page."""
    where, params = _filters(since=since, until=until, severities=severities, host=host,
                             subsystem=subsystem, q=q)
    if before_id is not None:
        where += " AND id < %(before_id)s"; params["before_id"] = before_id
    params["limit"] = limit + 1
    columns = _COLUMNS + (", raw" if with_raw else "")
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"SELECT {columns} FROM tectum_sense.events WHERE {where} "
            "ORDER BY id DESC LIMIT %(limit)s", params)
        rows = [_event(r) for r in await cur.fetchall()]
    more = len(rows) > limit
    rows = rows[:limit]
    return {"events": rows, "count": len(rows),
            "next_before_id": rows[-1]["id"] if more and rows else None}


async def get_event(pool, event_id: int) -> dict[str, Any] | None:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"SELECT {_COLUMNS}, raw FROM tectum_sense.events WHERE id = %s",
                          (event_id,))
        row = await cur.fetchone()
    return _event(row) if row else None


async def stats(pool, *, since: datetime | None = None, until: datetime | None = None,
                host: str | None = None, top: int = 10) -> dict[str, Any]:
    where, params = _filters(since=since, until=until, severities=None, host=host,
                             subsystem=None, q=None)
    params["top"] = top
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT severity, count(*) FROM tectum_sense.events WHERE {where} GROUP BY 1", params)
        by_severity = {name: 0 for name in SEVERITIES}
        by_severity.update({s: n for s, n in await cur.fetchall()})
        cur = await conn.execute(
            f"SELECT subsystem, count(*) FROM tectum_sense.events WHERE {where} "
            "GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 50", params)
        by_subsystem = {s: n for s, n in await cur.fetchall()}
        cur = await conn.execute(
            f"SELECT host, count(*) FROM tectum_sense.events WHERE {where} "
            "GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT %(top)s", params)
        top_hosts = [{"host": h, "events": n} for h, n in await cur.fetchall()]
        cur = await conn.execute(
            f"SELECT min(event_time), max(event_time) FROM tectum_sense.events WHERE {where}", params)
        first, last = await cur.fetchone()
    return {"total": sum(by_severity.values()), "by_severity": by_severity,
            "by_subsystem": by_subsystem, "top_hosts": top_hosts,
            "first_event": first.isoformat() if first else None,
            "last_event": last.isoformat() if last else None}


async def expire(pool, retention_days: float, batch: int = 5000) -> int:
    """Delete one batch of events past retention. Returns how many went."""
    if retention_days <= 0:
        return 0
    async with pool.connection() as conn:
        cur = await conn.execute(
            "DELETE FROM tectum_sense.events WHERE id IN ("
            "  SELECT id FROM tectum_sense.events "
            "  WHERE received_at < now() - make_interval(secs => %s) ORDER BY received_at LIMIT %s)",
            (retention_days * 86400.0, batch))
        return cur.rowcount
