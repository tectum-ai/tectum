-- Every file in this directory runs twice on a fresh install (once by the db image's
-- init, once by core's runner before it has a record), so each must be idempotent.

-- Call log: the gateway posts batches to core and may resend one after a lost reply.
-- event_id lets core drop the duplicates.
ALTER TABLE core.call_log ADD COLUMN IF NOT EXISTS event_id uuid;
CREATE UNIQUE INDEX IF NOT EXISTS call_log_event_id_idx ON core.call_log (event_id);
CREATE INDEX IF NOT EXISTS call_log_caller_idx ON core.call_log (caller, at DESC);

-- Finished jobs are pruned by age.
CREATE INDEX IF NOT EXISTS jobs_finished_idx ON core.jobs (finished_at)
    WHERE state IN ('done', 'failed', 'dead');

-- core.migrations: a module role may see and insert only its own module's rows.
-- Role tectum_<module> <-> module <module>. The table owner (core's superuser role)
-- is not subject to the policy.
ALTER TABLE core.migrations ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS module_own_rows ON core.migrations;
CREATE POLICY module_own_rows ON core.migrations
    USING ('tectum_' || module = current_user)
    WITH CHECK ('tectum_' || module = current_user);
