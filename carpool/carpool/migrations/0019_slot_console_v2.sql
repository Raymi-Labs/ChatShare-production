-- Additive only: mappings are an explicit administrator action, never a migration side effect.
ALTER TABLE accounts ADD COLUMN upstream_email TEXT NOT NULL DEFAULT '';
ALTER TABLE accounts ADD COLUMN upstream_plan TEXT NOT NULL DEFAULT '';
ALTER TABLE accounts ADD COLUMN upstream_expires_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE slot_jobs ADD COLUMN slot_id TEXT NOT NULL DEFAULT '';
ALTER TABLE slot_jobs ADD COLUMN host_job_id TEXT NOT NULL DEFAULT '';
CREATE UNIQUE INDEX idx_slot_host_job ON slot_jobs(host_job_id) WHERE host_job_id<>'';
UPDATE slot_snapshots SET sync_interval=300;
CREATE TABLE slot_mapping_batches (
 id TEXT PRIMARY KEY, actor TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE slot_mapping_rows (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 batch_id TEXT NOT NULL REFERENCES slot_mapping_batches(id),
 account_id TEXT NOT NULL, prefix TEXT NOT NULL,
 old_json TEXT NOT NULL DEFAULT '{}', new_json TEXT NOT NULL DEFAULT '{}',
 state TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
 applied_revision INTEGER NOT NULL DEFAULT -1,
 credential_version INTEGER NOT NULL DEFAULT 0,
 probe_job_id TEXT NOT NULL DEFAULT '', undone_at INTEGER NOT NULL DEFAULT 0,
 UNIQUE(batch_id,prefix)
);
CREATE INDEX idx_mapping_batch ON slot_mapping_rows(batch_id,id);
