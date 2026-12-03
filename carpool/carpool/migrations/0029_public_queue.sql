CREATE TABLE pb_queue (
 id TEXT PRIMARY KEY, email TEXT NOT NULL,
 tier TEXT NOT NULL CHECK(tier IN ('plus','pro')),
 state TEXT NOT NULL CHECK(state IN ('pending','waiting','reserved','claimed','cancelled','expired')),
 created_at INTEGER NOT NULL, confirmed_at INTEGER, expires_at INTEGER NOT NULL,
 account_id TEXT, mail_kind TEXT NOT NULL DEFAULT 'confirm',
 mail_attempts INTEGER NOT NULL DEFAULT 0, mail_next INTEGER NOT NULL,
 mail_locked INTEGER NOT NULL DEFAULT 0, mail_sent INTEGER, claimed_at INTEGER
);
CREATE UNIQUE INDEX pb_queue_active_email ON pb_queue(email,tier) WHERE state IN ('pending','waiting','reserved');
CREATE INDEX pb_queue_fifo ON pb_queue(state,tier,confirmed_at,created_at);
CREATE TABLE pb_queue_rate (bucket TEXT PRIMARY KEY, started_at INTEGER NOT NULL, count INTEGER NOT NULL);
