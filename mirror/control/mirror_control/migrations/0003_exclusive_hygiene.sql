CREATE TABLE commerce_exclusive_owners(account_id TEXT PRIMARY KEY REFERENCES accounts(account_id),client_id TEXT NOT NULL,subject_ref TEXT NOT NULL,assigned_at INTEGER NOT NULL);
CREATE TABLE commerce_hygiene_checks(account_id TEXT PRIMARY KEY REFERENCES accounts(account_id),operator TEXT NOT NULL,reason TEXT NOT NULL,checked_at INTEGER NOT NULL);
