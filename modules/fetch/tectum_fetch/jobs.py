"""Fetch work on the shared queue (``core.jobs``) and results in schema ``fetch``.

One fetch request is one parent row (kind ``fetch.request``) plus one child row
per source (kind ``fetch.source``). Workers claim children with
``FOR UPDATE SKIP LOCKED``. State meanings used here:

* ``queued``  waiting, or waiting to be retried (``run_after`` in the future)
* ``running`` claimed; the worker renews ``claimed_at`` as a lease
* ``done``    finished
* ``failed``  stopped on an error that a retry cannot fix
* ``dead``    retries exhausted

A parent stays ``running`` until no child is queued or running, then becomes
``done`` (at least one source produced a result, or there was nothing to
fetch) or ``failed`` (every source failed).

Every change to ``core.jobs`` goes through ``tectum_common.jobs``; this module adds
only what is fetch's own: the request record, documents, and the assembled context,
written in the same transaction that opens or closes the parent.
"""

from __future__ import annotations

from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from tectum_common import jobs as queue

from .assemble import build_context
from .sources.base import Document

KIND_REQUEST = "fetch.request"
KIND_SOURCE = "fetch.source"
CAPABILITIES = ["cpu"]
MAX_DEFERRALS = 20

Job = queue.Job


# ── submit ───────────────────────────────────────────────────────────────────


async def create_request(
    pool,
    packet: dict[str, Any],
    children: list[dict[str, Any]],
    *,
    max_attempts: int,
    priority: int = 0,
) -> int:
    """Insert the parent, the request record and every child in one transaction."""
    async with pool.connection() as conn, conn.transaction():
        request_id = await queue.open_parent(
            conn, KIND_REQUEST,
            {"query": packet["original_query"], "sources": len(children)},
            "fetch", priority=priority,
        )
        await conn.execute(
            "INSERT INTO tectum_fetch.requests (request_id, query, intent, depth, classifier, packet) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                request_id,
                packet["original_query"],
                packet["intent"],
                packet["depth"],
                packet["classifier"],
                Jsonb(packet),
            ),
        )
        for payload in children:
            await queue.enqueue(conn, KIND_SOURCE, payload, priority=priority,
                                max_attempts=max_attempts, parent_id=request_id)
        if not children:
            await _finalize_locked(conn, request_id)
    return request_id


# ── worker side ──────────────────────────────────────────────────────────────


async def claim(pool, worker_id: str) -> Job | None:
    async with pool.connection() as conn:
        return await queue.claim(conn, worker_id, [KIND_SOURCE], CAPABILITIES)


async def renew(pool, job_id: int, worker_id: str) -> bool:
    """Extend the lease. False means the job is no longer ours."""
    async with pool.connection() as conn:
        return await queue.renew(conn, job_id, worker_id)


async def complete(pool, job: Job, worker_id: str, result: dict[str, Any]) -> bool:
    async with pool.connection() as conn:
        return await queue.complete(conn, job.id, result, worker=worker_id)


async def fail(
    pool, job: Job, worker_id: str, error: str, *, retryable: bool, delay_s: float
) -> str:
    """Record a failure. Returns the new state: queued (will retry), dead or failed."""
    async with pool.connection() as conn:
        if not retryable:
            await queue.fail(conn, job.id, error[:500], worker=worker_id)
            return "failed"
        state = await queue.retry(conn, job.id, error[:500], worker=worker_id, delay_s=delay_s)
    # None: the job was no longer ours; report what would have happened.
    return state or ("queued" if job.attempts < job.max_attempts else "dead")


async def defer(pool, job: Job, worker_id: str, delay_s: float, reason: str) -> None:
    """Put a job back without spending an attempt (rate-limit queue, worker shutdown).
    The number of deferrals is kept in the payload (`deferrals`)."""
    async with pool.connection() as conn:
        await queue.defer(conn, job.id, delay_s, worker=worker_id, reason=reason[:500])


async def reap_stale(pool, lease_s: float) -> int:
    """Reclaim source jobs whose worker stopped renewing the lease (crash, kill -9)."""
    async with pool.connection() as conn:
        return len(await queue.reap_stale(conn, lease_s, kinds=[KIND_SOURCE]))


async def store_document(pool, request_id: int, job_id: int, doc: Document) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO tectum_fetch.documents
                (request_id, job_id, source_type, url, final_url, title, content, content_sha256,
                 raw_sha256, fetched_at, http_status, hop, primary_score, relevance, lean,
                 published, flags, meta)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (request_id, url) DO UPDATE SET
                job_id = EXCLUDED.job_id, source_type = EXCLUDED.source_type,
                final_url = EXCLUDED.final_url, title = EXCLUDED.title,
                content = EXCLUDED.content, content_sha256 = EXCLUDED.content_sha256,
                raw_sha256 = EXCLUDED.raw_sha256, fetched_at = EXCLUDED.fetched_at,
                http_status = EXCLUDED.http_status, hop = EXCLUDED.hop,
                primary_score = EXCLUDED.primary_score, relevance = EXCLUDED.relevance,
                lean = EXCLUDED.lean, published = EXCLUDED.published,
                flags = EXCLUDED.flags, meta = EXCLUDED.meta
            """,
            (
                request_id, job_id, doc.source_type, doc.url, doc.final_url, doc.title,
                doc.content, doc.content_sha256, doc.raw_sha256, doc.fetched_at,
                doc.http_status, doc.hop, doc.primary_score, doc.relevance, doc.lean,
                doc.published, Jsonb(doc.flags), Jsonb(doc.meta),
            ),
        )


# ── retention ────────────────────────────────────────────────────────────────

_RETENTION_LOCK = 4730_0001


async def cleanup(pool, *, retention_days: float, host_gate_idle_s: float,
                  batch: int = 500) -> dict[str, int]:
    """Delete expired data. One caller at a time (advisory try-lock), in bounded batches.

    Removing a request removes its documents and context (ON DELETE CASCADE). The
    matching rows in core.jobs belong to core and are left for core to prune.
    """
    out = {"requests": 0, "host_gate": 0}
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (_RETENTION_LOCK,))
        if not (await cur.fetchone())[0]:
            return out
        if retention_days > 0:
            cur = await conn.execute(
                "DELETE FROM tectum_fetch.requests WHERE request_id IN ("
                "  SELECT request_id FROM tectum_fetch.requests "
                "  WHERE created_at < now() - make_interval(secs => %s) "
                "  ORDER BY created_at LIMIT %s)",
                (retention_days * 86400.0, batch),
            )
            out["requests"] = cur.rowcount
        cur = await conn.execute(
            "DELETE FROM tectum_fetch.host_gate "
            "WHERE next_free < now() - make_interval(secs => %s)",
            (host_gate_idle_s,),
        )
        out["host_gate"] = cur.rowcount
    return out


# ── finishing a request ──────────────────────────────────────────────────────

_DOC_COLUMNS = (
    "id, source_type, url, final_url, title, content, content_sha256, raw_sha256, "
    "fetched_at, http_status, hop, primary_score, relevance, lean, published, flags, meta, job_id"
)


async def _finalize_locked(conn, request_id: int) -> None:
    """Assemble the context and close the parent. Caller holds the parent row lock."""
    counts: dict[str, int] = {}
    first_error = None
    for state, (count, error) in (await queue.child_states(conn, request_id)).items():
        counts[state] = count
        if state in ("failed", "dead"):
            first_error = first_error or error
    cur = await conn.execute(
        "SELECT packet FROM tectum_fetch.requests WHERE request_id = %s", (request_id,)
    )
    row = await cur.fetchone()
    packet = row[0] if row else {}
    async with conn.cursor(row_factory=dict_row) as dcur:
        await dcur.execute(
            f"SELECT {_DOC_COLUMNS} FROM tectum_fetch.documents WHERE request_id = %s ORDER BY id",
            (request_id,),
        )
        documents = await dcur.fetchall()
    text, included, flagged = build_context(packet, documents)
    if row:
        await conn.execute(
            "INSERT INTO tectum_fetch.contexts (request_id, context_text, document_count, flagged_count) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (request_id) DO UPDATE SET "
            "context_text = EXCLUDED.context_text, document_count = EXCLUDED.document_count, "
            "flagged_count = EXCLUDED.flagged_count, created_at = now()",
            (request_id, text, included, flagged),
        )
    total = sum(counts.values())
    ok = total == 0 or counts.get("done", 0) > 0
    summary = {
        "sources": counts,
        "documents": len(documents),
        "flagged_documents": sum(1 for d in documents if d["flags"]),
        "partial": ok and (counts.get("failed", 0) + counts.get("dead", 0)) > 0,
    }
    if ok:
        await queue.complete(conn, request_id, summary)
    else:
        await queue.fail(conn, request_id, first_error or "every source failed", result=summary)


async def finalize_ready(pool, request_id: int | None = None, limit: int = 20) -> int:
    """Close parents with no queued or running child. Safe to call from any worker, any time."""
    closed = 0
    async with pool.connection() as conn, conn.transaction():
        ready = await queue.lock_settled_parents(conn, KIND_REQUEST, job_id=request_id, limit=limit)
        for parent_id in ready:
            await _finalize_locked(conn, parent_id)
            closed += 1
    return closed


# ── reads ────────────────────────────────────────────────────────────────────


async def request_status(pool, request_id: int) -> dict[str, Any] | None:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT j.state, j.created_at, j.finished_at, j.result, j.error, r.packet "
            "FROM core.jobs j JOIN tectum_fetch.requests r ON r.request_id = j.id "
            "WHERE j.id = %s AND j.kind = %s",
            (request_id, KIND_REQUEST),
        )
        row = await cur.fetchone()
        if not row:
            return None
        cur = await conn.execute(
            "SELECT id, payload->>'source', coalesce(payload->>'feed_url', ''), state, attempts, "
            "max_attempts, error, result FROM core.jobs WHERE parent_id = %s ORDER BY id",
            (request_id,),
        )
        children = [
            {
                "job_id": c[0], "source": c[1], "feed_url": c[2] or None, "state": c[3],
                "attempts": c[4], "max_attempts": c[5], "error": c[6], "result": c[7],
            }
            for c in await cur.fetchall()
        ]
    return {
        "request_id": request_id,
        "state": row[0],
        "created_at": row[1].isoformat(),
        "finished_at": row[2].isoformat() if row[2] else None,
        "result": row[3],
        "error": row[4],
        "packet": row[5],
        "sources": children,
    }


async def request_context(pool, request_id: int) -> dict[str, Any] | None:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT context_text, document_count, flagged_count, created_at "
            "FROM tectum_fetch.contexts WHERE request_id = %s",
            (request_id,),
        )
        row = await cur.fetchone()
    if not row:
        return None
    return {
        "context": row[0], "document_count": row[1], "flagged_count": row[2],
        "assembled_at": row[3].isoformat(),
    }


async def request_documents(pool, request_id: int) -> list[dict[str, Any]]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"SELECT {_DOC_COLUMNS} FROM tectum_fetch.documents WHERE request_id = %s ORDER BY id",
            (request_id,),
        )
        rows = await cur.fetchall()
    for row in rows:
        row["fetched_at"] = row["fetched_at"].isoformat()
    return rows


async def queue_counts(pool) -> dict[tuple[str, str], int]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT kind, state, count(*) FROM core.jobs WHERE kind IN (%s, %s) GROUP BY 1, 2",
            (KIND_REQUEST, KIND_SOURCE),
        )
        return {(kind, state): count for kind, state, count in await cur.fetchall()}
