CREATE TABLE account_serving_sites (
    account_id TEXT PRIMARY KEY REFERENCES accounts(account_id),
    site TEXT NOT NULL CHECK (site IN ('public','commercial')),
    configured_at INTEGER NOT NULL
);
CREATE TABLE serving_site_activation (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    activated_at INTEGER NOT NULL
);
