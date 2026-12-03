-- Additive recovery metadata. Original terminal states remain backward-readable.
CREATE TABLE pb_task_recovery (
 task_id TEXT PRIMARY KEY REFERENCES pb_tasks(task_id),
 lost_at INTEGER NOT NULL,
 deadline_at INTEGER NOT NULL,
 last_checked_at INTEGER NOT NULL,
 reason TEXT NOT NULL DEFAULT 'unobserved',
 progress_key TEXT NOT NULL DEFAULT '',
 attempts_404 INTEGER NOT NULL DEFAULT 0,
 first_404_at INTEGER NOT NULL DEFAULT 0,
 read_paused INTEGER NOT NULL DEFAULT 0,
 outcome TEXT NOT NULL DEFAULT 'checking',
 released_at INTEGER,
 late_terminal TEXT NOT NULL DEFAULT ''
);
CREATE TABLE pb_execution_observer (
 id INTEGER PRIMARY KEY CHECK(id=1),
 boot_at INTEGER NOT NULL,
 seen_at INTEGER NOT NULL
);
