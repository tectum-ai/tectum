"""SQL for the reason module: runs and their divergence data in schema tectum_reason,
inference jobs on core.jobs (kind ``reason.run``, capability ``gpu``)."""

from __future__ import annotations

from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from tectum_common import jobs

from .quorum import RunResult

KIND_RUN = "reason.run"
CAPABILITY = "gpu"

_RUN = (
    "r.id, r.job_id, r.question, r.topic, r.intent, r.state, r.source, r.options, r.plan, "
    "r.notes, r.fetch_request_id, r.fetch_document_ids, r.context_chars, r.memory_entry_id, "
    "r.synthesis, r.synthesis_model, r.synthesis_method, r.similarity_method, r.agreement, "
    "r.error, r.created_at, r.started_at, r.finished_at, r.busy"
)


def _iso(row: dict[str, Any]) -> dict[str, Any]:
    for key in ("created_at", "started_at", "finished_at"):
        if row.get(key) is not None:
            row[key] = row[key].isoformat()
    if row.get("agreement") is not None:
        row["agreement"] = round(float(row["agreement"]), 4)
    return row


# ── creating runs ────────────────────────────────────────────────────────────


async def create_queued_run(pool, *, question: str, topic: str, intent: str,
                            options: dict[str, Any], max_attempts: int) -> dict[str, Any]:
    """The run and its inference job, in one transaction."""
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "INSERT INTO tectum_reason.runs (question, topic, intent, options) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (question, topic, intent, Jsonb(options)),
        )
        (run_id,) = await cur.fetchone()
        job_id = await jobs.enqueue(conn, KIND_RUN, {"run_id": run_id}, capability=CAPABILITY,
                                    max_attempts=max_attempts)
        await conn.execute("UPDATE tectum_reason.runs SET job_id = %s WHERE id = %s",
                           (job_id, run_id))
    return {"run_id": run_id, "job_id": job_id, "state": "queued"}


async def create_memory_run(pool, *, question: str, topic: str, intent: str,
                            options: dict[str, Any], hit: dict[str, Any]) -> int:
    """A run answered from memory: no inference, done at once."""
    provenance = hit.get("provenance") or {}
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO tectum_reason.runs (question, topic, intent, options, state, source, "
            "synthesis, synthesis_method, memory_entry_id, fetch_request_id, fetch_document_ids, "
            "notes, started_at, finished_at) "
            "VALUES (%s, %s, %s, %s, 'done', 'memory', %s, 'memory', %s, %s, %s, %s, now(), now()) "
            "RETURNING id",
            (question, topic, intent, Jsonb(options), hit.get("content", ""), hit.get("id"),
             provenance.get("fetch_request_id"), provenance.get("fetch_document_ids") or [],
             Jsonb([f"answered from memory entry {hit.get('id')} "
                    f"(similarity {hit.get('similarity')}, match {hit.get('match')})"])),
        )
        return (await cur.fetchone())[0]


# ── worker side ──────────────────────────────────────────────────────────────


async def claim_run(pool, worker_id: str) -> tuple[jobs.Job, dict[str, Any]] | None:
    async with pool.connection() as conn:
        job = await jobs.claim(conn, worker_id, [KIND_RUN], [CAPABILITY])
        if job is None:
            return None
        run_id = job.payload.get("run_id") if isinstance(job.payload, dict) else None
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "UPDATE tectum_reason.runs r SET state = 'running', "
                "started_at = coalesce(started_at, now()) WHERE r.id = %s AND r.state <> 'done' "
                f"RETURNING {_RUN}", (run_id,))
            run = await cur.fetchone()
        if run is None:
            await jobs.fail(conn, job.id, "the run for this job does not exist", worker=worker_id)
            return None
        return job, run


async def renew(pool, job_id: int, worker_id: str) -> bool:
    """Extend the lease. False means the job is no longer ours."""
    async with pool.connection() as conn:
        return await jobs.renew(conn, job_id, worker_id)


async def requeue_waiting(pool, job_id: int, run_id: int, worker_id: str, delay_s: float,
                          reason: str, busy: dict[str, Any] | None = None) -> None:
    """The model host went away, or has no room: back to the queue without spending an
    attempt. The note is added once, however often the run is deferred for the same reason.
    `busy` is the busy reply to show whoever asks about the run meanwhile."""
    async with pool.connection() as conn, conn.transaction():
        await jobs.defer(conn, job_id, delay_s, worker=worker_id, reason=reason[:300])
        await conn.execute(
            "UPDATE tectum_reason.runs SET state = 'queued', busy = %s, "
            "notes = CASE WHEN notes @> %s THEN notes ELSE notes || %s END "
            "WHERE id = %s AND state = 'running'",
            (Jsonb(busy) if busy is not None else None, Jsonb([reason]), Jsonb([reason]), run_id))


async def set_busy(pool, run_id: int, busy: dict[str, Any] | None) -> None:
    """What the run is waiting for right now (None: nothing; it has the host)."""
    async with pool.connection() as conn:
        await conn.execute("UPDATE tectum_reason.runs SET busy = %s WHERE id = %s",
                           (Jsonb(busy) if busy is not None else None, run_id))


async def waited_s(pool, run_id: int) -> float:
    """Seconds since a worker first took this run (or since it was asked, if none has)."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT extract(epoch FROM now() - coalesce(started_at, created_at)) "
            "FROM tectum_reason.runs WHERE id = %s", (run_id,))
        row = await cur.fetchone()
    return float(row[0]) if row and row[0] is not None else 0.0


async def fail_run(pool, job_id: int, run_id: int, worker_id: str, error: str,
                   notes: list[str]) -> str:
    """A run that a retry cannot fix (the lineup is not configured, or every named model
    is refused): failed at once, with the reason as its error."""
    async with pool.connection() as conn, conn.transaction():
        await jobs.fail(conn, job_id, error[:500], worker=worker_id)
        await conn.execute(
            "UPDATE tectum_reason.runs SET state = 'failed', error = %s, notes = notes || %s, "
            "busy = NULL, finished_at = now() WHERE id = %s AND state = 'running'",
            (error[:500], Jsonb(notes), run_id))
    return "failed"


async def retry_or_fail(pool, job_id: int, run_id: int, worker_id: str, error: str,
                        notes: list[str]) -> str:
    """A failed attempt: retried with backoff, or the run fails once attempts are used up."""
    async with pool.connection() as conn, conn.transaction():
        state = await jobs.retry(conn, job_id, error, worker=worker_id)
        final = state != "queued"
        await conn.execute(
            "UPDATE tectum_reason.runs SET state = %s, error = %s, notes = notes || %s, busy = NULL, "
            "finished_at = CASE WHEN %s THEN now() END WHERE id = %s AND state = 'running'",
            ("failed" if final else "queued", error[:500], Jsonb(notes), final, run_id))
    return "failed" if final else "queued"


async def save_result(pool, job_id: int, run_id: int, worker_id: str, run: dict[str, Any],
                      result: RunResult, *, fetch_request_id: int | None,
                      fetch_document_ids: list[int], context_chars: int) -> bool:
    """Everything a run produced, in one transaction: raw answers, similarities, the claim
    table, drift, synthesis. Then the job is completed."""
    async with pool.connection() as conn, conn.transaction():
        for table in ("answers", "similarities", "claims", "claim_mentions", "model_drift"):
            await conn.execute(f"DELETE FROM tectum_reason.{table} WHERE run_id = %s", (run_id,))
        for a in result.answers:
            await conn.execute(
                "INSERT INTO tectum_reason.answers (run_id, model, endpoint, ok, content, thinking, "
                "error, batch, duration_ms, tokens_in, tokens_out, drift) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (run_id, a.model, a.endpoint, a.ok, a.content, a.thinking, a.error, a.batch,
                 a.duration_ms, a.tokens_in, a.tokens_out, a.drift))
        for (model_a, model_b), similarity in result.similarities.items():
            await conn.execute(
                "INSERT INTO tectum_reason.similarities VALUES (%s,%s,%s,%s)",
                (run_id, model_a, model_b, similarity))
        for c in result.claims:
            await conn.execute(
                "INSERT INTO tectum_reason.claims (run_id, cluster, label, claim, models, support, "
                "answered, contradicts) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (run_id, c["cluster"], c["label"], c["claim"], c["models"], c["support"],
                 c["answered"], c["contradicts"]))
        for m in result.mentions:
            await conn.execute(
                "INSERT INTO tectum_reason.claim_mentions (run_id, cluster, model, claim) "
                "VALUES (%s,%s,%s,%s)", (run_id, m["cluster"], m["model"], m["claim"]))
        for d in result.drift:
            await conn.execute(
                "INSERT INTO tectum_reason.model_drift (run_id, model, topic, intent, drift, "
                "mean_similarity, solo_claims, contested_claims, total_claims, answered, method) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (run_id, d["model"], run["topic"], run["intent"], d["drift"],
                 d["mean_similarity"], d["solo_claims"], d["contested_claims"],
                 d["total_claims"], d["answered"], d["method"]))
        await conn.execute(
            "UPDATE tectum_reason.runs SET state = 'done', finished_at = now(), error = NULL, busy = NULL, "
            "plan = %s, notes = notes || %s, synthesis = %s, synthesis_model = %s, "
            "synthesis_method = %s, synthesis_thinking = %s, similarity_method = %s, "
            "agreement = %s, fetch_request_id = %s, fetch_document_ids = %s, context_chars = %s "
            "WHERE id = %s",
            (Jsonb(result.plan), Jsonb(result.notes), result.synthesis, result.synthesis_model,
             result.synthesis_method, result.synthesis_thinking, result.similarity_method,
             result.agreement, fetch_request_id, fetch_document_ids, context_chars, run_id))
        return await jobs.complete(
            conn, job_id, {"run_id": run_id, "answers": len(result.answered)}, worker=worker_id)


async def set_memory_entry(pool, run_id: int, entry_id: int) -> None:
    async with pool.connection() as conn:
        await conn.execute("UPDATE tectum_reason.runs SET memory_entry_id = %s WHERE id = %s",
                           (entry_id, run_id))


async def reap(pool, lease_s: float) -> int:
    """Runs whose worker went silent go back to the queue (or fail when attempts are used up)."""
    async with pool.connection() as conn, conn.transaction():
        reaped = await jobs.reap_stale(conn, lease_s, kinds=[KIND_RUN])
        for job_id, state in reaped:
            await conn.execute(
                "UPDATE tectum_reason.runs SET state = %s, "
                "error = CASE WHEN %s THEN 'the worker stopped and no attempts are left' END, "
                "finished_at = CASE WHEN %s THEN now() END, "
                "notes = notes || '[\"worker went silent; run reclaimed\"]'::jsonb "
                "WHERE job_id = %s AND state = 'running'",
                ("queued" if state == "queued" else "failed", state != "queued",
                 state != "queued", job_id))
        return len(reaped)


# ── retention ────────────────────────────────────────────────────────────────

_RETENTION_LOCK = 4720_0001


async def cleanup_runs(pool, *, retention_days: float, batch: int = 500) -> int:
    """Delete finished runs older than the retention, oldest first, one bounded batch.

    Only `done` and `failed` runs: a run still queued or running is never touched,
    however old. Answers, similarities, claims and their wordings go with the run
    (ON DELETE CASCADE). The per-model drift rows stay: they are the history that is
    charted over time, and keep the run's id as a plain number. One caller at a time (advisory try-lock), so several
    workers do not queue up behind each other. The core.jobs rows belong to core.
    """
    if retention_days <= 0:
        return 0
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (_RETENTION_LOCK,))
        if not (await cur.fetchone())[0]:
            return 0
        cur = await conn.execute(
            "DELETE FROM tectum_reason.runs WHERE id IN ("
            "  SELECT id FROM tectum_reason.runs "
            "  WHERE state IN ('done', 'failed') "
            "    AND coalesce(finished_at, created_at) < now() - make_interval(secs => %s) "
            "  ORDER BY coalesce(finished_at, created_at) LIMIT %s)",
            (retention_days * 86400.0, batch),
        )
        return cur.rowcount


async def cleanup_drift(pool, *, retention_days: float, batch: int = 5000) -> int:
    """Delete per-model drift rows older than their own, longer retention: one bounded batch."""
    if retention_days <= 0:
        return 0
    async with pool.connection() as conn:
        cur = await conn.execute(
            "DELETE FROM tectum_reason.model_drift WHERE id IN ("
            "  SELECT id FROM tectum_reason.model_drift "
            "  WHERE created_at < now() - make_interval(secs => %s) ORDER BY created_at LIMIT %s)",
            (retention_days * 86400.0, batch))
        return cur.rowcount


# ── reads ────────────────────────────────────────────────────────────────────


# Each answer's wall time in seconds (the call, failed or not), beside the raw milliseconds.
_SECONDS = "round(duration_ms / 1000.0, 2)::float8 AS seconds"


async def get_run(pool, run_id: int) -> dict[str, Any] | None:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"SELECT {_RUN} FROM tectum_reason.runs r WHERE r.id = %s", (run_id,))
        run = await cur.fetchone()
        if run is None:
            return None
        await cur.execute(
            f"SELECT model, endpoint, ok, error, batch, duration_ms, {_SECONDS}, drift "
            "FROM tectum_reason.answers WHERE run_id = %s ORDER BY id", (run_id,))
        run["answers"] = await cur.fetchall()
        await cur.execute(
            "SELECT label, count(*) AS n FROM tectum_reason.claims WHERE run_id = %s GROUP BY 1",
            (run_id,))
        run["claim_counts"] = {r["label"]: r["n"] for r in await cur.fetchall()}
    run["warnings"] = warnings_of(run.get("notes"))
    return _iso(run)


def warnings_of(notes: Any) -> list[str]:
    """The notes that are warnings (a refused or silent synthesis model, ...), on their own."""
    return [n for n in notes or [] if isinstance(n, str) and n.startswith("WARNING: ")]


async def list_runs(pool, *, state: str | None, limit: int, offset: int) -> dict[str, Any]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT r.id, r.question, r.topic, r.intent, r.state, r.source, r.agreement, "
            "r.synthesis_method, r.created_at, r.finished_at, "
            "(SELECT count(*) FROM tectum_reason.answers a WHERE a.run_id = r.id AND a.ok) AS answers, "
            "(SELECT count(*) FROM tectum_reason.claims c WHERE c.run_id = r.id "
            "   AND c.label = 'contested') AS contested "
            "FROM tectum_reason.runs r WHERE (%(state)s::text IS NULL OR r.state = %(state)s) "
            "ORDER BY r.id DESC LIMIT %(limit)s OFFSET %(offset)s",
            {"state": state, "limit": limit, "offset": offset})
        rows = [_iso(r) for r in await cur.fetchall()]
    return {"runs": rows, "limit": limit, "offset": offset}


async def divergence(pool, run_id: int) -> dict[str, Any] | None:
    """The full per-run report: raw answers, similarity matrix, claim table, drift."""
    run = await get_run(pool, run_id)
    if run is None:
        return None
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"SELECT model, endpoint, ok, content, error, batch, duration_ms, {_SECONDS}, "
            "tokens_in, tokens_out, drift FROM tectum_reason.answers WHERE run_id = %s ORDER BY id",
            (run_id,))
        answers = await cur.fetchall()
        await cur.execute(
            "SELECT model_a, model_b, similarity FROM tectum_reason.similarities "
            "WHERE run_id = %s ORDER BY 1, 2", (run_id,))
        similarities = await cur.fetchall()
        await cur.execute(
            "SELECT cluster, label, claim, models, support, answered, contradicts "
            "FROM tectum_reason.claims WHERE run_id = %s ORDER BY cluster", (run_id,))
        claims = await cur.fetchall()
        await cur.execute(
            "SELECT cluster, model, claim FROM tectum_reason.claim_mentions "
            "WHERE run_id = %s ORDER BY id", (run_id,))
        mentions = await cur.fetchall()
        await cur.execute(
            "SELECT model, drift, mean_similarity, solo_claims, contested_claims, total_claims, "
            "method FROM tectum_reason.model_drift WHERE run_id = %s ORDER BY drift DESC", (run_id,))
        drift = await cur.fetchall()
    for claim in claims:
        claim["wordings"] = [{"model": m["model"], "claim": m["claim"]}
                             for m in mentions if m["cluster"] == claim["cluster"]]
    return {
        "run_id": run_id, "question": run["question"], "state": run["state"],
        "source": run["source"], "topic": run["topic"], "intent": run["intent"],
        "similarity_method": run["similarity_method"], "agreement": run["agreement"],
        "plan": run["plan"], "notes": run["notes"],
        "answers": answers, "similarities": similarities,
        "claims": claims, "claim_counts": run["claim_counts"], "model_drift": drift,
        "synthesis": run["synthesis"], "synthesis_model": run["synthesis_model"],
        "synthesis_method": run["synthesis_method"],
    }


async def model_drift(pool, *, model: str | None, topic: str | None, intent: str | None,
                      limit: int) -> dict[str, Any]:
    """Per-model history (newest first) and a per-model summary over the same filter."""
    where = ("(%(model)s::text IS NULL OR d.model = %(model)s) AND "
             "(%(topic)s::text IS NULL OR d.topic = %(topic)s) AND "
             "(%(intent)s::text IS NULL OR d.intent = %(intent)s)")
    params = {"model": model, "topic": topic, "intent": intent, "limit": limit}
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT d.run_id, d.model, d.topic, d.intent, d.drift, d.mean_similarity, "
            "d.solo_claims, d.contested_claims, d.total_claims, d.answered, d.method, d.created_at "
            f"FROM tectum_reason.model_drift d WHERE {where} "
            "ORDER BY d.created_at DESC, d.id DESC LIMIT %(limit)s", params)
        history = await cur.fetchall()
        await cur.execute(
            "SELECT d.model, count(*) AS runs, round(avg(d.drift)::numeric, 4)::float8 AS mean_drift, "
            "round(max(d.drift)::numeric, 4)::float8 AS max_drift, "
            "sum(d.solo_claims)::int AS solo_claims, sum(d.contested_claims)::int AS contested_claims, "
            "sum(d.total_claims)::int AS total_claims "
            f"FROM tectum_reason.model_drift d WHERE {where} GROUP BY d.model ORDER BY mean_drift DESC",
            params)
        summary = await cur.fetchall()
    for row in history:
        row["created_at"] = row["created_at"].isoformat()
    return {"filter": {"model": model, "topic": topic, "intent": intent},
            "summary": summary, "history": history}


async def counts(pool) -> dict[str, int]:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT state, count(*) FROM tectum_reason.runs GROUP BY 1")
        return {state: n for state, n in await cur.fetchall()}
