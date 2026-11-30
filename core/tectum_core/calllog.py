"""Call log: validation and the shapes shared by the API, the database and tests.

The gateway posts batches (`POST /call-log`); pulse reads (`GET /call-log`,
`GET /call-log/summary`). Module roles have no access to core.call_log itself.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

MAX_BATCH = 1000
MAX_PAGE = 500
MAX_GROUPS = 500
GROUP_COLUMNS = ("target", "tool", "caller")
MAX_FUTURE_SKEW_S = 60.0


class CallEntry(BaseModel):
    id: uuid.UUID | None = None           # client-generated; makes a resend harmless
    at: float | None = None               # epoch seconds; default: when core received it
    caller: str = Field(min_length=1, max_length=128)
    target: str = Field(min_length=1, max_length=128)
    tool: str = Field(min_length=1, max_length=256)
    ok: bool
    latency_ms: int = Field(ge=0, le=86_400_000)
    error_kind: str | None = Field(default=None, max_length=64)
    bytes_in: int | None = Field(default=None, ge=0, le=2_000_000_000)
    bytes_out: int | None = Field(default=None, ge=0, le=2_000_000_000)


class CallBatch(BaseModel):
    entries: list[CallEntry] = Field(min_length=1, max_length=MAX_BATCH)


@dataclass(frozen=True)
class CallRow:
    event_id: uuid.UUID | None
    at: float
    caller: str
    target: str
    tool: str
    ok: bool
    latency_ms: int
    error_kind: str | None
    bytes_in: int | None
    bytes_out: int | None


def to_rows(batch: CallBatch, now: float | None = None) -> list[CallRow]:
    now = time.time() if now is None else now
    rows = []
    for e in batch.entries:
        at = now if e.at is None else min(e.at, now + MAX_FUTURE_SKEW_S)
        rows.append(
            CallRow(e.id, at, e.caller, e.target, e.tool, e.ok, e.latency_ms,
                    e.error_kind, e.bytes_in, e.bytes_out)
        )
    return rows


@dataclass(frozen=True)
class CallFilter:
    since: float | None = None
    until: float | None = None
    target: str | None = None
    tool: str | None = None
    caller: str | None = None
    ok: bool | None = None


def parse_time(value: str | None, name: str) -> float | None:
    """Epoch seconds or ISO 8601 (naive means UTC). Raises ValueError naming the parameter."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{name} must be epoch seconds or ISO 8601") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def encode_cursor(at: float, row_id: int) -> str:
    return f"{int(round(at * 1_000_000))}.{row_id}"


def decode_cursor(cursor: str | None) -> tuple[float, int] | None:
    if not cursor:
        return None
    micros, _, row_id = cursor.partition(".")
    try:
        return int(micros) / 1_000_000, int(row_id)
    except ValueError:
        raise ValueError("before is not a cursor returned by this API") from None


def parse_group_by(value: str | None) -> tuple[str, ...]:
    names = tuple(p.strip() for p in (value or "target,tool").split(",") if p.strip())
    if not names or len(set(names)) != len(names) or any(n not in GROUP_COLUMNS for n in names):
        raise ValueError(f"group_by must be a comma list drawn from {', '.join(GROUP_COLUMNS)}")
    return names


def entry_dict(row_id: int, row: CallRow) -> dict[str, Any]:
    return {
        "id": row_id,
        "event_id": str(row.event_id) if row.event_id else None,
        "at": row.at,
        "caller": row.caller,
        "target": row.target,
        "tool": row.tool,
        "ok": row.ok,
        "latency_ms": row.latency_ms,
        "error_kind": row.error_kind,
        "bytes_in": row.bytes_in,
        "bytes_out": row.bytes_out,
    }
