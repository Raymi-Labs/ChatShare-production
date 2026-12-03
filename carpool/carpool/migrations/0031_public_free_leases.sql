-- migrate:foreign_keys=off
-- Extend anonymous leases to Free without changing existing identity or task IDs.
-- Rebuild without renaming the old parent: referencing tables retain pb_leases.
CREATE TABLE pb_leases_expanded (
 lease_id TEXT PRIMARY KEY,
 owner_id INTEGER NOT NULL REFERENCES pb_owners(id),
 visitor_hash TEXT NOT NULL REFERENCES pb_visitors(visitor_hash),
 account_id TEXT NOT NULL REFERENCES accounts(account_id),
 tier TEXT NOT NULL CHECK(tier IN ('free','plus','pro')),
 created_at INTEGER NOT NULL, activity_at INTEGER NOT NULL,
 released_at INTEGER, release_reason TEXT NOT NULL DEFAULT ''
);
INSERT INTO pb_leases_expanded SELECT * FROM pb_leases;
DROP TABLE pb_leases;
ALTER TABLE pb_leases_expanded RENAME TO pb_leases;
CREATE UNIQUE INDEX pb_one_tier ON pb_leases(visitor_hash,tier) WHERE released_at IS NULL;
CREATE INDEX pb_capacity ON pb_leases(account_id) WHERE released_at IS NULL;
