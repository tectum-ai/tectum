-- Why a run is waiting, when it waits for the model host: who has it, what for, and
-- about how long (the busy reply of docs/MODULE_CONTRACT.md section 10). NULL when it
-- is not waiting for the host.
ALTER TABLE tectum_reason.runs ADD COLUMN IF NOT EXISTS busy jsonb;
