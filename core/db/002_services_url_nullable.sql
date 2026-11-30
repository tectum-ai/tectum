-- Contract v0.1: a worker with no port heartbeats with url = null.
ALTER TABLE core.services ALTER COLUMN url DROP NOT NULL;
