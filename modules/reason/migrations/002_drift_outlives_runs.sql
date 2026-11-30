-- Per-model drift is a history to chart over time: it must outlive the run it was
-- measured on. Runs are deleted by retention; drift rows stay. run_id becomes a plain
-- column (the id of a run that may no longer exist) instead of a cascading foreign key.
DO $$
DECLARE
    fk text;
BEGIN
    FOR fk IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'tectum_reason.model_drift'::regclass AND contype = 'f'
    LOOP
        EXECUTE format('ALTER TABLE tectum_reason.model_drift DROP CONSTRAINT %I', fk);
    END LOOP;
END $$;

COMMENT ON COLUMN tectum_reason.model_drift.run_id IS
    'Id of the run this was measured on. Not a foreign key: the run may have been deleted by retention.';
