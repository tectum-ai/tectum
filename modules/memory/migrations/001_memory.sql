-- memory module schema (tectum_memory, owned by role tectum_memory).
-- Needs the pgvector extension, which core's 001_core.sql installs.

CREATE TABLE IF NOT EXISTS tectum_memory.entries (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    query         text        NOT NULL,   -- the question this entry answers; recall matches on it
    query_hash    text        NOT NULL UNIQUE,  -- sha256 of the normalised query: one entry per question
    content       text        NOT NULL,   -- the answer handed back on a hit
    topic         text        NOT NULL DEFAULT '',
    intent        text        NOT NULL DEFAULT 'reference',
    source_type   text        NOT NULL DEFAULT 'synthesis',
    confidence    real        NOT NULL DEFAULT 1.0,
    ttl_days      real        NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz NOT NULL,
    last_used_at  timestamptz,
    hit_count     int         NOT NULL DEFAULT 0,

    -- Embedding of `query`. Untyped vector: the dimension depends on the configured
    -- model, and vectors from different models are never compared with each other.
    embedding     public.vector,
    embed_model   text,
    embed_state   text        NOT NULL DEFAULT 'pending'
                  CHECK (embed_state IN ('ready', 'pending')),

    -- Provenance: ids in the fetch module. Plain ids, no foreign key: another
    -- module's schema is reached through its API, never through SQL.
    fetch_request_id   bigint,
    fetch_document_ids bigint[]    NOT NULL DEFAULT '{}',
    meta               jsonb       NOT NULL DEFAULT '{}',

    -- Full-text fallback. match_tsv is what recall matches when no embedding
    -- can be made; search_tsv is what browse/search looks through.
    match_tsv   tsvector GENERATED ALWAYS AS (
        to_tsvector('english', query || ' ' || topic)) STORED,
    search_tsv  tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', query || ' ' || topic), 'A') ||
        setweight(to_tsvector('english', left(content, 200000)), 'C')) STORED
);

CREATE INDEX IF NOT EXISTS entries_expires_idx ON tectum_memory.entries (expires_at);
CREATE INDEX IF NOT EXISTS entries_intent_idx  ON tectum_memory.entries (intent, created_at DESC);
CREATE INDEX IF NOT EXISTS entries_state_idx   ON tectum_memory.entries (embed_state, embed_model);
CREATE INDEX IF NOT EXISTS entries_match_idx   ON tectum_memory.entries USING gin (match_tsv);
CREATE INDEX IF NOT EXISTS entries_search_idx  ON tectum_memory.entries USING gin (search_tsv);
CREATE INDEX IF NOT EXISTS entries_fetch_idx   ON tectum_memory.entries (fetch_request_id)
    WHERE fetch_request_id IS NOT NULL;
