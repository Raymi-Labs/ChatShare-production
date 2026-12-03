CREATE TABLE pb_tickets (
 ticket_hash TEXT PRIMARY KEY,
 lease_id TEXT NOT NULL REFERENCES pb_leases(lease_id),
 expires_at INTEGER NOT NULL, used_at INTEGER
);
CREATE TABLE pb_content (
 account_id TEXT NOT NULL REFERENCES accounts(account_id),
 content_id TEXT NOT NULL,
 owner_id INTEGER NOT NULL REFERENCES pb_owners(id),
 created_at INTEGER NOT NULL,
 PRIMARY KEY(account_id,content_id)
);
