-- reason module schema (tectum_reason). Divergence between models is kept as
-- data: every raw answer, every pairwise similarity, every claim and who made
-- it, and each model's distance from the group, per run.

-- One row per question asked.
CREATE TABLE IF NOT EXISTS tectum_reason.runs (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id             bigint,                 -- core.jobs row doing the inference, if any
    question           text        NOT NULL,
    topic              text        NOT NULL DEFAULT '',
    intent             text        NOT NULL DEFAULT 'reference',
    state              text        NOT NULL DEFAULT 'queued'
                       CHECK (state IN ('queued', 'running', 'done', 'failed')),
    source             text        NOT NULL DEFAULT 'quorum'
                       CHECK (source IN ('quorum', 'memory')),
    options            jsonb       NOT NULL DEFAULT '{}',
    plan               jsonb,                  -- what the VRAM planner decided
    notes              jsonb       NOT NULL DEFAULT '[]',   -- things that degraded, in order
    fetch_request_id   bigint,                 -- ids in the fetch module (plain ids, no FK)
    fetch_document_ids bigint[]    NOT NULL DEFAULT '{}',
    context_chars      int         NOT NULL DEFAULT 0,
    memory_entry_id    bigint,                 -- entry recalled from, or stored to
    synthesis          text,
    synthesis_model    text,
    synthesis_method   text,                   -- model | template | memory
    synthesis_thinking text,
    similarity_method  text,                   -- embedding | lexical
    agreement          real,                   -- mean pairwise similarity of the answers
    error              text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    started_at         timestamptz,
    finished_at        timestamptz
);
CREATE INDEX IF NOT EXISTS runs_created_idx ON tectum_reason.runs (created_at DESC);
CREATE INDEX IF NOT EXISTS runs_state_idx ON tectum_reason.runs (state);

-- Every contributor's raw answer, kept whether or not it agreed with anyone.
CREATE TABLE IF NOT EXISTS tectum_reason.answers (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      bigint      NOT NULL REFERENCES tectum_reason.runs(id) ON DELETE CASCADE,
    model       text        NOT NULL,
    endpoint    text        NOT NULL DEFAULT '',
    ok          boolean     NOT NULL,
    content     text        NOT NULL DEFAULT '',
    thinking    text        NOT NULL DEFAULT '',
    error       text,
    batch       int         NOT NULL DEFAULT 0,   -- which planner batch it ran in
    duration_ms int,
    tokens_in   int,
    tokens_out  int,
    drift       real,                             -- 1 - cosine(answer, group centroid)
    UNIQUE (run_id, model)
);

-- Pairwise similarity between answers (model_a < model_b).
CREATE TABLE IF NOT EXISTS tectum_reason.similarities (
    run_id     bigint NOT NULL REFERENCES tectum_reason.runs(id) ON DELETE CASCADE,
    model_a    text   NOT NULL,
    model_b    text   NOT NULL,
    similarity real   NOT NULL,
    PRIMARY KEY (run_id, model_a, model_b)
);

-- The claim table: one row per cluster of equivalent claims.
CREATE TABLE IF NOT EXISTS tectum_reason.claims (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      bigint NOT NULL REFERENCES tectum_reason.runs(id) ON DELETE CASCADE,
    cluster     int    NOT NULL,
    label       text   NOT NULL CHECK (label IN ('consensus', 'majority', 'contested', 'solo')),
    claim       text   NOT NULL,              -- representative wording
    models      text[] NOT NULL,              -- who made it
    support     int    NOT NULL,
    answered    int    NOT NULL,              -- how many models answered in this run
    contradicts int[]  NOT NULL DEFAULT '{}', -- clusters this one conflicts with
    UNIQUE (run_id, cluster)
);
CREATE INDEX IF NOT EXISTS claims_label_idx ON tectum_reason.claims (label);

-- Each claim as a model worded it, and the cluster it was put in.
CREATE TABLE IF NOT EXISTS tectum_reason.claim_mentions (
    id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id  bigint NOT NULL REFERENCES tectum_reason.runs(id) ON DELETE CASCADE,
    cluster int    NOT NULL,
    model   text   NOT NULL,
    claim   text   NOT NULL
);
CREATE INDEX IF NOT EXISTS claim_mentions_run_idx ON tectum_reason.claim_mentions (run_id, cluster);

-- Per-model drift, one row per model per run: the series to chart over time.
CREATE TABLE IF NOT EXISTS tectum_reason.model_drift (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id          bigint      NOT NULL REFERENCES tectum_reason.runs(id) ON DELETE CASCADE,
    model           text        NOT NULL,
    topic           text        NOT NULL DEFAULT '',
    intent          text        NOT NULL DEFAULT '',
    drift           real        NOT NULL,   -- 0 = at the centroid; larger = further from the group
    mean_similarity real,                   -- mean similarity to the other answers
    solo_claims     int         NOT NULL DEFAULT 0,
    contested_claims int        NOT NULL DEFAULT 0,
    total_claims    int         NOT NULL DEFAULT 0,
    answered        int         NOT NULL,   -- models that answered in this run
    method          text        NOT NULL,   -- embedding | lexical
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, model)
);
CREATE INDEX IF NOT EXISTS model_drift_model_idx ON tectum_reason.model_drift (model, created_at DESC);
CREATE INDEX IF NOT EXISTS model_drift_topic_idx ON tectum_reason.model_drift (topic, created_at DESC);
