-- sense module schema (tectum_sense): one row per event received.

CREATE TABLE IF NOT EXISTS tectum_sense.events (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    received_at  timestamptz NOT NULL DEFAULT now(),
    event_time   timestamptz NOT NULL,           -- from the message when it carries one, else received_at
    origin       text        NOT NULL DEFAULT 'syslog' CHECK (origin IN ('syslog', 'http')),
    source_addr  text        NOT NULL DEFAULT '',  -- who sent it to us (UDP peer, or the calling module)
    host         text        NOT NULL DEFAULT '',  -- the host the event is about
    app          text        NOT NULL DEFAULT '',
    subsystem    text        NOT NULL DEFAULT 'system',
    severity     text        NOT NULL DEFAULT 'info'
                 CHECK (severity IN ('critical', 'high', 'medium', 'low', 'info')),
    severity_num smallint,                       -- syslog severity 0-7 as sent, when there was one
    facility     smallint,
    event_key    text        NOT NULL DEFAULT '',
    src_addr     text,                           -- addresses mentioned in the event, best effort
    dst_addr     text,
    message      text        NOT NULL,
    raw          text        NOT NULL DEFAULT '',
    search_tsv   tsvector GENERATED ALWAYS AS (
        to_tsvector('simple', host || ' ' || app || ' ' || event_key || ' ' || message)) STORED
);

CREATE INDEX IF NOT EXISTS events_time_idx      ON tectum_sense.events (event_time DESC, id DESC);
CREATE INDEX IF NOT EXISTS events_received_idx  ON tectum_sense.events (received_at);
CREATE INDEX IF NOT EXISTS events_severity_idx  ON tectum_sense.events (severity, event_time DESC);
CREATE INDEX IF NOT EXISTS events_host_idx      ON tectum_sense.events (host, event_time DESC);
CREATE INDEX IF NOT EXISTS events_subsystem_idx ON tectum_sense.events (subsystem, event_time DESC);
CREATE INDEX IF NOT EXISTS events_search_idx    ON tectum_sense.events USING gin (search_tsv);
