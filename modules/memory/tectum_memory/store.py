"""SQL for the memory module: entries in schema tectum_memory, embed jobs on core.jobs.

An entry is indexed by the embedding of its *query* (the question), not of its
content: a later question phrased differently lands near it, and the stored
content is the answer handed back. One entry per normalised question.
"""

from __future__ import annotations

import hashlib
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from tectum_common import jobs

KIND_EMBED = "memory.embed"
EMBED_CAPABILITY = "gpu"  # waits on the queue until an embedding model is reachable
_JOB_LEASE_S = 300.0

_COLUMNS = (
    "e.id, e.query, e.content, e.topic, e.intent, e.source_type, e.confidence, e.ttl_days, "
    "e.created_at, e.expires_at, e.last_used_at, e.hit_count, e.embed_state, e.embed_model, "
    "e.fetch_request_id, e.fetch_document_ids, e.meta"
)


def normalise(query: str) -> str:
    return " ".join(query.lower().split())


def query_hash(query: str) -> str:
    return hashlib.sha256(normalise(query).encode("utf-8")).hexdigest()


def _entry(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for key in ("created_at", "expires_at", "last_used_at"):
        if out.get(key) is not None:
            out[key] = out[key].isoformat()
    request_id = out.pop("fetch_request_id", None)
    document_ids = list(out.pop("fetch_document_ids", None) or [])
    # Ids in the fetch module. Resolve them through its API: GET /fetch/{request_id}/documents.
    out["provenance"] = {"fetch_request_id": request_id, "fetch_document_ids": document_ids}
    for key in ("similarity", "coverage"):
        if out.get(key) is not None:
            out[key] = round(float(out[key]), 4)
    return out


# ── write ────────────────────────────────────────────────────────────────────

_UPSERT = """
INSERT INTO tectum_memory.entries AS e
    (query, query_hash, content, topic, intent, source_type, confidence, ttl_days, expires_at,
     embedding, embed_model, embed_state, fetch_request_id, fetch_document_ids, meta)
VALUES (%(query)s, %(hash)s, %(content)s, %(topic)s, %(intent)s, %(source_type)s, %(confidence)s,
        %(ttl)s, now() + make_interval(secs => %(ttl)s * 86400.0),
        %(vec)s::vector, %(model)s, CASE WHEN %(vec)s::vector IS NULL THEN 'pending' ELSE 'ready' END,
        %(request_id)s, %(document_ids)s, %(meta)s)
ON CONFLICT (query_hash) DO UPDATE SET
    query = EXCLUDED.query, content = EXCLUDED.content, topic = EXCLUDED.topic,
    intent = EXCLUDED.intent, source_type = EXCLUDED.source_type,
    confidence = EXCLUDED.confidence, ttl_days = EXCLUDED.ttl_days,
    created_at = now(), expires_at = EXCLUDED.expires_at,
    -- Same question, same vector: keep the one we have if no new one was made.
    embedding = COALESCE(EXCLUDED.embedding, e.embedding),
    embed_model = COALESCE(EXCLUDED.embed_model, e.embed_model),
    embed_state = CASE WHEN COALESCE(EXCLUDED.embedding, e.embedding) IS NULL
                       THEN 'pending' ELSE 'ready' END,
    fetch_request_id = EXCLUDED.fetch_request_id,
    fetch_document_ids = EXCLUDED.fetch_document_ids, meta = EXCLUDED.meta
RETURNING e.id, e.expires_at, e.embed_state, (xmax <> 0) AS replaced
"""


async def _queue_embed_job(conn, entry_id: int, max_attempts: int) -> bool:
    cur = await conn.execute(
        "SELECT 1 FROM core.jobs WHERE kind = %s AND state IN ('queued', 'running') "
        "AND payload->>'entry_id' = %s LIMIT 1",
        (KIND_EMBED, str(entry_id)),
    )
    if await cur.fetchone():
        return False
    await jobs.enqueue(conn, KIND_EMBED, {"entry_id": entry_id},
                       capability=EMBED_CAPABILITY, max_attempts=max_attempts)
    return True


async def upsert_entry(
    pool,
    *,
    query: str,
    content: str,
    topic: str,
    intent: str,
    source_type: str,
    confidence: float,
    ttl_days: float,
    vector: str | None,
    model: str | None,
    fetch_request_id: int | None,
    fetch_document_ids: list[int],
    meta: dict[str, Any],
    job_max_attempts: int,
) -> dict[str, Any]:
    """Insert or replace the entry for this question; queue an embed job if it has no vector."""
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            _UPSERT,
            {
                "query": query, "hash": query_hash(query), "content": content, "topic": topic,
                "intent": intent, "source_type": source_type, "confidence": confidence,
                "ttl": ttl_days, "vec": vector, "model": model if vector else None,
                "request_id": fetch_request_id, "document_ids": fetch_document_ids,
                "meta": Jsonb(meta),
            },
        )
        entry_id, expires_at, state, replaced = await cur.fetchone()
        queued = False
        if state == "pending":
            queued = await _queue_embed_job(conn, entry_id, job_max_attempts)
    return {
        "id": entry_id, "expires_at": expires_at.isoformat(), "embed_state": state,
        "replaced": bool(replaced), "embed_job_queued": queued,
    }


async def set_embedding(pool, entry_id: int, vector: str, model: str) -> bool:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE tectum_memory.entries SET embedding = %s::vector, embed_model = %s, "
            "embed_state = 'ready' WHERE id = %s",
            (vector, model, entry_id),
        )
        return cur.rowcount == 1


async def bump_hits(pool, ids: list[int]) -> None:
    if not ids:
        return
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE tectum_memory.entries SET hit_count = hit_count + 1, last_used_at = now() "
            "WHERE id = ANY(%s)",
            (ids,),
        )


# ── recall ───────────────────────────────────────────────────────────────────

_SEMANTIC = f"""
SELECT * FROM (
    SELECT {_COLUMNS},
           -- CASE guards the operator: vectors of another dimension are never compared.
           CASE WHEN vector_dims(e.embedding) = %(dims)s
                THEN 1 - (e.embedding <=> %(vec)s::vector) END AS similarity
    FROM tectum_memory.entries e
    WHERE e.embed_state = 'ready' AND e.embed_model = %(model)s
      AND e.expires_at > now()
      AND (%(intent)s::text IS NULL OR e.intent = %(intent)s)
) e
WHERE similarity >= %(threshold)s
ORDER BY similarity DESC, created_at DESC
LIMIT %(limit)s
"""


async def recall_semantic(
    pool, *, vector: str, dims: int, model: str, threshold: float, limit: int,
    intent: str | None,
) -> list[dict[str, Any]]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            _SEMANTIC,
            {"vec": vector, "dims": dims, "model": model, "threshold": threshold,
             "limit": limit, "intent": intent},
        )
        return [_entry(r) | {"match": "semantic"} for r in await cur.fetchall()]


_FULLTEXT = f"""
WITH t AS (
    SELECT terms,
           (SELECT string_agg(quote_literal(x), ' | ') FROM unnest(terms) x)::tsquery AS any_term
    FROM (SELECT tsvector_to_array(to_tsvector('english', %(query)s)) AS terms) s
)
SELECT {_COLUMNS}, cov.coverage
FROM tectum_memory.entries e
CROSS JOIN t
CROSS JOIN LATERAL (
    SELECT count(*) FILTER (WHERE x = ANY(tsvector_to_array(e.match_tsv)))::float8
           / greatest(cardinality(t.terms), 1) AS coverage
    FROM unnest(t.terms) x
) cov
WHERE e.match_tsv @@ t.any_term
  AND e.expires_at > now()
  AND (%(intent)s::text IS NULL OR e.intent = %(intent)s)
  AND (NOT %(pending_only)s OR e.embed_state = 'pending')
  AND cov.coverage >= %(min_coverage)s
ORDER BY cov.coverage DESC, e.created_at DESC
LIMIT %(limit)s
"""


async def recall_fulltext(
    pool, *, query: str, min_coverage: float, limit: int, intent: str | None,
    pending_only: bool = False,
) -> list[dict[str, Any]]:
    """Entries whose question shares at least ``min_coverage`` of this query's terms."""
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            _FULLTEXT,
            {"query": query, "min_coverage": min_coverage, "limit": limit, "intent": intent,
             "pending_only": pending_only},
        )
        return [_entry(r) | {"match": "fulltext", "similarity": None}
                for r in await cur.fetchall()]


# ── browse / delete ──────────────────────────────────────────────────────────


async def get_entry(pool, entry_id: int) -> dict[str, Any] | None:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"SELECT {_COLUMNS} FROM tectum_memory.entries e WHERE e.id = %s", (entry_id,)
        )
        row = await cur.fetchone()
    return _entry(row) if row else None


async def browse(
    pool, *, q: str | None, intent: str | None, fetch_request_id: int | None,
    include_expired: bool, limit: int, offset: int,
) -> dict[str, Any]:
    """List entries, newest first, or search them (query, topic and content). No hit counting."""
    where = [
        "(%(intent)s::text IS NULL OR e.intent = %(intent)s)",
        "(%(request_id)s::bigint IS NULL OR e.fetch_request_id = %(request_id)s)",
        "(%(include_expired)s OR e.expires_at > now())",
    ]
    order = "e.created_at DESC, e.id DESC"
    if q:
        where.append("e.search_tsv @@ websearch_to_tsquery('english', %(q)s)")
        order = "ts_rank(e.search_tsv, websearch_to_tsquery('english', %(q)s)) DESC, " + order
    params = {"q": q, "intent": intent, "request_id": fetch_request_id,
              "include_expired": include_expired, "limit": limit, "offset": offset}
    clause = " AND ".join(where)
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"SELECT {_COLUMNS}, (e.expires_at <= now()) AS expired "
            f"FROM tectum_memory.entries e WHERE {clause} ORDER BY {order} "
            "LIMIT %(limit)s OFFSET %(offset)s",
            params,
        )
        rows = [_entry(r) for r in await cur.fetchall()]
        await cur.execute(
            f"SELECT count(*) AS n FROM tectum_memory.entries e WHERE {clause}", params
        )
        total = (await cur.fetchone())["n"]
    return {"total": total, "limit": limit, "offset": offset, "entries": rows}


async def delete_entries(pool, ids: list[int]) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute("DELETE FROM tectum_memory.entries WHERE id = ANY(%s)", (ids,))
        return cur.rowcount


async def delete_where(
    pool, *, intent: str | None, older_than_days: float | None, expired: bool
) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "DELETE FROM tectum_memory.entries e WHERE "
            "(%(intent)s::text IS NULL OR e.intent = %(intent)s) AND "
            "(%(older)s::float8 IS NULL OR "
            " e.created_at < now() - make_interval(secs => %(older)s * 86400.0)) AND "
            "(NOT %(expired)s OR e.expires_at <= now())",
            {"intent": intent, "older": older_than_days, "expired": expired},
        )
        return cur.rowcount


async def cleanup_expired(pool, batch: int = 1000) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "DELETE FROM tectum_memory.entries WHERE id IN ("
            "  SELECT id FROM tectum_memory.entries WHERE expires_at <= now() "
            "  ORDER BY expires_at LIMIT %s)",
            (batch,),
        )
        return cur.rowcount


async def counts(pool) -> dict[str, int]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT embed_state, count(*) FROM tectum_memory.entries GROUP BY 1"
        )
        out = {state: n for state, n in await cur.fetchall()}
        cur = await conn.execute(
            "SELECT count(*) FROM core.jobs WHERE kind = %s AND state = 'queued'", (KIND_EMBED,)
        )
        out["embed_jobs_queued"] = (await cur.fetchone())[0]
    return out


# ── embed jobs (tectum_common.jobs; contract section 9) ─────────────────────


async def claim_embed_job(pool, worker_id: str) -> jobs.Job | None:
    async with pool.connection() as conn:
        return await jobs.claim(conn, worker_id, [KIND_EMBED], [EMBED_CAPABILITY])


async def finish_job(pool, job_id: int, worker_id: str, result: dict[str, Any]) -> None:
    async with pool.connection() as conn:
        await jobs.complete(conn, job_id, result, worker=worker_id)


async def fail_job(pool, job_id: int, worker_id: str, error: str) -> None:
    """A failure no retry can fix."""
    async with pool.connection() as conn:
        await jobs.fail(conn, job_id, error, worker=worker_id)


async def retry_job(pool, job_id: int, worker_id: str, error: str) -> str | None:
    async with pool.connection() as conn:
        return await jobs.retry(conn, job_id, error, worker=worker_id)


async def defer_job(pool, job_id: int, worker_id: str, delay_s: float, reason: str) -> None:
    """Back to the queue without spending an attempt: the model went away, the job did
    not fail."""
    async with pool.connection() as conn:
        await jobs.defer(conn, job_id, delay_s, worker=worker_id, reason=reason[:300])


async def reap_stale_jobs(pool) -> int:
    async with pool.connection() as conn:
        return len(await jobs.reap_stale(conn, _JOB_LEASE_S, kinds=[KIND_EMBED]))


async def entry_query(pool, entry_id: int) -> str | None:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT query FROM tectum_memory.entries WHERE id = %s", (entry_id,)
        )
        row = await cur.fetchone()
    return row[0] if row else None


async def requeue_other_models(pool, model: str, max_attempts: int, batch: int = 200) -> int:
    """Entries embedded with a different model cannot be compared with new queries:
    mark them pending and queue a job each, a batch at a time."""
    queued = 0
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "UPDATE tectum_memory.entries SET embed_state = 'pending' WHERE id IN ("
            "  SELECT id FROM tectum_memory.entries "
            "  WHERE embed_state = 'ready' AND embed_model IS DISTINCT FROM %s "
            "  ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED) RETURNING id",
            (model, batch),
        )
        for (entry_id,) in await cur.fetchall():
            queued += 1 if await _queue_embed_job(conn, entry_id, max_attempts) else 0
    return queued
