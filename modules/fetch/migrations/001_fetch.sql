-- fetch module schema. Idempotent: safe to run on every boot.
-- Schema tectum_fetch, owned by role tectum_fetch.
-- The schema and the role are created by core (WP-01b) or, until that is merged,
-- by scripts/provision.sql.

-- One row per fetch request. request_id is the id of the parent row in core.jobs.
CREATE TABLE IF NOT EXISTS tectum_fetch.requests (
    request_id  bigint      PRIMARY KEY,
    query       text        NOT NULL,
    intent      text        NOT NULL,
    depth       text        NOT NULL,
    classifier  text        NOT NULL,          -- 'model' | 'rules'
    packet      jsonb       NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS requests_created_idx ON tectum_fetch.requests (created_at);

-- One row per fetched source document. Provenance columns: url, final_url,
-- fetched_at, raw_sha256 (bytes as received), content_sha256 (text as stored).
CREATE TABLE IF NOT EXISTS tectum_fetch.documents (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id     bigint      NOT NULL REFERENCES tectum_fetch.requests(request_id) ON DELETE CASCADE,
    job_id         bigint      NOT NULL,       -- child row in core.jobs that fetched it
    source_type    text        NOT NULL CHECK (source_type IN ('rss','web','wiki')),
    url            text        NOT NULL,
    final_url      text        NOT NULL,
    title          text        NOT NULL DEFAULT '',
    content        text        NOT NULL,
    content_sha256 text        NOT NULL,
    raw_sha256     text        NOT NULL,
    fetched_at     timestamptz NOT NULL,
    http_status    int,
    hop            int         NOT NULL DEFAULT 0,
    primary_score  real,
    relevance      real,
    lean           text        NOT NULL DEFAULT 'unknown',
    published      text        NOT NULL DEFAULT '',
    flags          jsonb       NOT NULL DEFAULT '[]',   -- sanitizer findings
    meta           jsonb       NOT NULL DEFAULT '{}',
    UNIQUE (request_id, url)
);
CREATE INDEX IF NOT EXISTS documents_request_idx ON tectum_fetch.documents (request_id);
CREATE INDEX IF NOT EXISTS documents_hash_idx ON tectum_fetch.documents (content_sha256);

-- Assembled context for a finished request.
CREATE TABLE IF NOT EXISTS tectum_fetch.contexts (
    request_id     bigint      PRIMARY KEY REFERENCES tectum_fetch.requests(request_id) ON DELETE CASCADE,
    context_text   text        NOT NULL,
    document_count int         NOT NULL,
    flagged_count  int         NOT NULL DEFAULT 0,
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- Per-host rate limit shared by every worker process: the next instant at which
-- a request to this host may start.
CREATE TABLE IF NOT EXISTS tectum_fetch.host_gate (
    host       text        PRIMARY KEY,
    next_free  timestamptz NOT NULL,
    denied     boolean     NOT NULL DEFAULT false
);
