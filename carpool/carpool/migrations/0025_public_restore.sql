CREATE TABLE pb_restore_batches (
 batch_id TEXT PRIMARY KEY REFERENCES pb_freeze_batches(batch_id),
 resumed_at INTEGER NOT NULL
);
