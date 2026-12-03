CREATE TABLE IF NOT EXISTS account_serving_sites (
    account_id    TEXT    NOT NULL REFERENCES accounts(account_id),
    site          TEXT    NOT NULL,
    configured_at INTEGER NOT NULL,
    public_seats  INTEGER NOT NULL DEFAULT 3,
    PRIMARY KEY (account_id, site)
);
