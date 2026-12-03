-- Anonymous identity is independent of commercial users and entitlements.
CREATE TABLE pb_visitors (visitor_hash TEXT PRIMARY KEY, created_at INTEGER NOT NULL);
CREATE TABLE pb_owners (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 visitor_hash TEXT NOT NULL REFERENCES pb_visitors(visitor_hash),
 account_id TEXT NOT NULL REFERENCES accounts(account_id),
 UNIQUE(visitor_hash, account_id)
);
CREATE TABLE pb_leases (
 lease_id TEXT PRIMARY KEY,
 owner_id INTEGER NOT NULL REFERENCES pb_owners(id),
 visitor_hash TEXT NOT NULL REFERENCES pb_visitors(visitor_hash),
 account_id TEXT NOT NULL REFERENCES accounts(account_id),
 tier TEXT NOT NULL CHECK(tier IN ('plus','pro')),
 created_at INTEGER NOT NULL, activity_at INTEGER NOT NULL,
 released_at INTEGER, release_reason TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX pb_one_tier ON pb_leases(visitor_hash,tier) WHERE released_at IS NULL;
CREATE INDEX pb_capacity ON pb_leases(account_id) WHERE released_at IS NULL;
CREATE TABLE pb_tasks (
 task_id TEXT PRIMARY KEY,
 lease_id TEXT NOT NULL REFERENCES pb_leases(lease_id),
 kind TEXT NOT NULL CHECK(kind IN ('chat','upload','research')),
 state TEXT NOT NULL CHECK(state IN ('running','completed','failed','cancelled')),
 started_at INTEGER NOT NULL, finished_at INTEGER
);
CREATE INDEX pb_running ON pb_tasks(lease_id) WHERE state='running';
