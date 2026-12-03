ALTER TABLE accounts ADD COLUMN binding_revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE slot_jobs ADD COLUMN binding_revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE slot_jobs ADD COLUMN lease_until INTEGER NOT NULL DEFAULT 0;
ALTER TABLE slot_jobs ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0;
ALTER TABLE slot_jobs ADD COLUMN worker_token TEXT NOT NULL DEFAULT '';
-- Old workers must be stopped before this migration; abandoned jobs are reclaimable.
UPDATE slot_jobs SET state='queued' WHERE state='running';
