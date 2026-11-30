"""The job queue on core.jobs (contract section 9).

Every function takes a psycopg 3 AsyncConnection in autocommit mode and issues
one statement, so each state change is atomic and a module's role (SELECT,
INSERT, UPDATE on core.jobs) is all it needs.

    queued --claim--> running --complete--> done
                         |--fail----------> failed   a retry cannot fix it
                         |--retry---------> queued   run_after in the future
                         |--retry (attempts used up)--> dead
                         '--defer---------> queued   later, and no attempt spent

While it runs, a worker calls `renew` to keep its lease; `reap_stale` returns jobs
whose lease ran out. `defer` is for work that could not be tried at all (rate
limit, the model host is off, the worker is shutting down): it is not a failure.

A job with children stays `running` until they have all finished: `complete`
refuses it before then, and `reap_stale` never touches it.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

TERMINAL = ("done", "failed", "dead")
RETRY_BASE_S = 5.0
RETRY_CAP_S = 600.0

_COLUMNS = (
    "id, kind, capability, payload, state, priority, attempts, max_attempts,"
    " claimed_by, parent_id, result, error"
)


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    capability: str
    payload: Any
    state: str
    priority: int
    attempts: int
    max_attempts: int
    claimed_by: str | None
    parent_id: int | None
    result: Any
    error: str | None


def retry_delay_s(attempts: int, base: float = RETRY_BASE_S, cap: float = RETRY_CAP_S) -> float:
    """Backoff before the next try, given how many attempts have been made."""
    return min(cap, base * (2 ** min(max(attempts, 1) - 1, 20)))


def _job(row: Any) -> Job | None:
    return Job(*row) if row is not None else None


async def enqueue(
    conn: Any,
    kind: str,
    payload: Any,
    *,
    capability: str = "cpu",
    priority: int = 0,
    max_attempts: int = 3,
    delay_s: float = 0.0,
    parent_id: int | None = None,
) -> int:
    cur = await conn.execute(
        "INSERT INTO core.jobs (kind, capability, payload, priority, max_attempts, run_after, parent_id)"
        " VALUES (%s, %s, %s::jsonb, %s, %s, now() + make_interval(secs => %s), %s) RETURNING id",
        (kind, capability, json.dumps(payload), priority, max_attempts, delay_s, parent_id),
    )
    return (await cur.fetchone())[0]


async def claim(
    conn: Any, worker: str, kinds: Sequence[str], capabilities: Sequence[str] = ("cpu",)
) -> Job | None:
    """Take the next runnable job of one of `kinds`, or None. Safe under any concurrency."""
    cur = await conn.execute(
        "UPDATE core.jobs SET state = 'running', claimed_by = %s, claimed_at = now(),"
        " attempts = attempts + 1"
        " WHERE id = (SELECT id FROM core.jobs"
        "   WHERE state = 'queued' AND kind = ANY(%s) AND capability = ANY(%s) AND run_after <= now()"
        "   ORDER BY priority DESC, id FOR UPDATE SKIP LOCKED LIMIT 1)"
        f" RETURNING {_COLUMNS}",
        (worker, list(kinds), list(capabilities)),
    )
    return _job(await cur.fetchone())


async def open_parent(
    conn: Any, kind: str, payload: Any, owner: str, *, priority: int = 0,
    capability: str = "cpu",
) -> int:
    """Insert a job that is `running` from the start: a parent that only waits for the
    children the caller is about to enqueue (in the same transaction, if it wants
    them created together). It never appears on the queue and no reaper touches it."""
    cur = await conn.execute(
        "INSERT INTO core.jobs (kind, capability, payload, state, priority, attempts,"
        " max_attempts, claimed_by, claimed_at)"
        " VALUES (%s, %s, %s::jsonb, 'running', %s, 1, 1, %s, now()) RETURNING id",
        (kind, capability, json.dumps(payload), priority, owner),
    )
    return (await cur.fetchone())[0]


async def lock_settled_parents(
    conn: Any, kind: str, *, job_id: int | None = None, limit: int = 20
) -> list[int]:
    """Ids of running jobs of `kind` whose children have all finished, row-locked for
    the caller's transaction (others skip them). Call inside `conn.transaction()`,
    then close each with `complete` or `fail`. A job with no children counts as settled."""
    cur = await conn.execute(
        "SELECT p.id FROM core.jobs p"
        " WHERE p.kind = %s AND p.state = 'running' AND (%s::bigint IS NULL OR p.id = %s)"
        " AND NOT EXISTS (SELECT 1 FROM core.jobs c WHERE c.parent_id = p.id"
        "                 AND c.state IN ('queued', 'running'))"
        " ORDER BY p.id LIMIT %s FOR UPDATE OF p SKIP LOCKED",
        (kind, job_id, job_id, limit),
    )
    return [r[0] for r in await cur.fetchall()]


async def child_states(conn: Any, parent_id: int) -> dict[str, tuple[int, str | None]]:
    """{state: (count, an error text if any)} over the children of a job."""
    cur = await conn.execute(
        "SELECT state, count(*), min(error) FROM core.jobs WHERE parent_id = %s GROUP BY state",
        (parent_id,),
    )
    return {state: (count, error) for state, count, error in await cur.fetchall()}


async def renew(conn: Any, job_id: int, worker: str) -> bool:
    """Extend the lease on a job this worker is running. False means it is no longer
    ours (reaped, finished or deferred elsewhere): stop working on it."""
    cur = await conn.execute(
        "UPDATE core.jobs SET claimed_at = now()"
        " WHERE id = %s AND state = 'running' AND claimed_by = %s",
        (job_id, worker),
    )
    return cur.rowcount == 1


async def defer(
    conn: Any, job_id: int, delay_s: float, *, worker: str | None = None,
    reason: str | None = None,
) -> int | None:
    """Hand a running job back to the queue for `delay_s` without spending an attempt.

    Returns how many times the job has now been deferred (kept in the payload as
    `deferrals` when the payload is an object, so a caller can give up eventually),
    or None if nothing changed (not running, or another worker's)."""
    cur = await conn.execute(
        "UPDATE core.jobs SET state = 'queued', claimed_by = NULL, claimed_at = NULL,"
        " attempts = GREATEST(attempts - 1, 0), error = %s,"
        " run_after = now() + make_interval(secs => %s),"
        " payload = CASE WHEN jsonb_typeof(payload) = 'object' THEN jsonb_set(payload, '{deferrals}',"
        "   to_jsonb(COALESCE((payload->>'deferrals')::int, 0) + 1)) ELSE payload END"
        " WHERE id = %s AND state = 'running' AND (%s::text IS NULL OR claimed_by = %s)"
        " RETURNING COALESCE((payload->>'deferrals')::int, 0)",
        (reason[:4000] if reason else None, max(0.0, delay_s), job_id, worker, worker),
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def get(conn: Any, job_id: int) -> Job | None:
    cur = await conn.execute(f"SELECT {_COLUMNS} FROM core.jobs WHERE id = %s", (job_id,))
    return _job(await cur.fetchone())


async def complete(conn: Any, job_id: int, result: Any = None, *, worker: str | None = None) -> bool:
    """Mark a running job done. Returns False, changing nothing, if the job is not
    running, belongs to another worker, or still has unfinished children."""
    cur = await conn.execute(
        "UPDATE core.jobs j SET state = 'done', finished_at = now(), result = %s::jsonb, error = NULL"
        " WHERE j.id = %s AND j.state = 'running' AND (%s::text IS NULL OR j.claimed_by = %s)"
        " AND NOT EXISTS (SELECT 1 FROM core.jobs c WHERE c.parent_id = j.id"
        "                 AND c.state IN ('queued', 'running'))",
        (json.dumps(result), job_id, worker, worker),
    )
    return cur.rowcount == 1


async def fail(
    conn: Any, job_id: int, error: str, *, worker: str | None = None, result: Any = None
) -> bool:
    """A failure that a retry cannot fix: the job goes to `failed` and stays there.
    `result` may carry what is known about the failure (a parent's per-child summary)."""
    cur = await conn.execute(
        "UPDATE core.jobs SET state = 'failed', finished_at = now(), error = %s,"
        " result = COALESCE(%s::jsonb, result)"
        " WHERE id = %s AND state = 'running' AND (%s::text IS NULL OR claimed_by = %s)",
        (error[:4000], None if result is None else json.dumps(result), job_id, worker, worker),
    )
    return cur.rowcount == 1


async def retry(
    conn: Any,
    job_id: int,
    error: str,
    *,
    worker: str | None = None,
    delay_s: float | None = None,
) -> str | None:
    """A failure worth another try: back to `queued` with run_after in the future, or
    `dead` once attempts are used up. Returns the new state, or None if nothing changed."""
    cur = await conn.execute(
        "UPDATE core.jobs SET"
        " state = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'queued' END,"
        " finished_at = CASE WHEN attempts >= max_attempts THEN now() END,"
        " run_after = now() + make_interval(secs => COALESCE(%s::float8,"
        "   LEAST(%s::float8, %s::float8 * power(2, LEAST(GREATEST(attempts, 1) - 1, 20))))),"
        " claimed_by = NULL, claimed_at = NULL, error = %s"
        " WHERE id = %s AND state = 'running' AND (%s::text IS NULL OR claimed_by = %s)"
        " RETURNING state",
        (delay_s, RETRY_CAP_S, RETRY_BASE_S, error[:4000], job_id, worker, worker),
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def children_settled(conn: Any, parent_id: int) -> bool:
    """True when the job has no child still queued or running."""
    cur = await conn.execute(
        "SELECT NOT EXISTS (SELECT 1 FROM core.jobs WHERE parent_id = %s"
        " AND state IN ('queued', 'running'))",
        (parent_id,),
    )
    return bool((await cur.fetchone())[0])


async def reap_stale(
    conn: Any, older_than_s: float, *, kinds: Sequence[str] | None = None
) -> list[tuple[int, str]]:
    """Return jobs whose worker went silent to the queue (as a retry; `dead` when
    attempts are used up). Never touches a job that has children: a parent is
    `running` by design with no live worker. Returns [(id, new_state)]."""
    cur = await conn.execute(
        "UPDATE core.jobs j SET"
        " state = CASE WHEN j.attempts >= j.max_attempts THEN 'dead' ELSE 'queued' END,"
        " finished_at = CASE WHEN j.attempts >= j.max_attempts THEN now() END,"
        " run_after = now(), claimed_by = NULL, claimed_at = NULL,"
        " error = 'worker went silent'"
        " WHERE j.state = 'running' AND j.claimed_at < now() - make_interval(secs => %s)"
        " AND (%s::text[] IS NULL OR j.kind = ANY(%s))"
        " AND NOT EXISTS (SELECT 1 FROM core.jobs c WHERE c.parent_id = j.id)"
        " RETURNING j.id, j.state",
        (older_than_s, list(kinds) if kinds is not None else None,
         list(kinds) if kinds is not None else None),
    )
    return [(r[0], r[1]) for r in await cur.fetchall()]
