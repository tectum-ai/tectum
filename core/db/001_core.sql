-- Core schema. Runs once on an empty data directory; WP-01 adds the migration runner
-- that applies this and later files idempotently.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE SCHEMA IF NOT EXISTS core;

CREATE TABLE IF NOT EXISTS core.migrations (
    module      text        NOT NULL,
    filename    text        NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (module, filename)
);

-- Registry: one row per running module instance.
CREATE TABLE IF NOT EXISTS core.services (
    name         text        NOT NULL,
    instance     text        NOT NULL,
    url          text        NOT NULL,
    version      text        NOT NULL,
    capabilities text[]      NOT NULL DEFAULT '{}',
    manifest     jsonb       NOT NULL,
    health       jsonb       NOT NULL DEFAULT '{}',
    first_seen   timestamptz NOT NULL DEFAULT now(),
    last_seen    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (name, instance)
);

-- Job queue. Claim with:
--   UPDATE core.jobs SET state='running', claimed_by=$1, claimed_at=now(), attempts=attempts+1
--   WHERE id = (SELECT id FROM core.jobs
--               WHERE state='queued' AND kind=$2 AND capability = ANY($3) AND run_after <= now()
--               ORDER BY priority DESC, id FOR UPDATE SKIP LOCKED LIMIT 1)
--   RETURNING *;
CREATE TABLE IF NOT EXISTS core.jobs (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind         text        NOT NULL,
    capability   text        NOT NULL DEFAULT 'cpu',
    payload      jsonb       NOT NULL,
    state        text        NOT NULL DEFAULT 'queued'
                 CHECK (state IN ('queued','running','done','failed','dead')),
    priority     int         NOT NULL DEFAULT 0,
    attempts     int         NOT NULL DEFAULT 0,
    max_attempts int         NOT NULL DEFAULT 3,
    run_after    timestamptz NOT NULL DEFAULT now(),
    claimed_by   text,
    claimed_at   timestamptz,
    finished_at  timestamptz,
    result       jsonb,
    error        text,
    parent_id    bigint REFERENCES core.jobs(id) ON DELETE CASCADE,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS jobs_claim_idx ON core.jobs (kind, capability, priority DESC, id)
    WHERE state = 'queued';
CREATE INDEX IF NOT EXISTS jobs_parent_idx ON core.jobs (parent_id);

-- Every call through the gateway. This is the analytics source for pulse.
CREATE TABLE IF NOT EXISTS core.call_log (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    caller      text        NOT NULL,
    target      text        NOT NULL,   -- module or external MCP name
    tool        text        NOT NULL,
    ok          boolean     NOT NULL,
    latency_ms  int         NOT NULL,
    error_kind  text,
    bytes_in    int,
    bytes_out   int
);
CREATE INDEX IF NOT EXISTS call_log_at_idx ON core.call_log (at DESC);
CREATE INDEX IF NOT EXISTS call_log_target_idx ON core.call_log (target, tool, at DESC);
