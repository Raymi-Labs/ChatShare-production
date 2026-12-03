CREATE TABLE proxy_pool (
    proxy_id             TEXT PRIMARY KEY,
    url                  TEXT NOT NULL,
    exit_ip              TEXT,
    state                TEXT NOT NULL DEFAULT 'available'
                         CHECK (state IN ('available', 'in_use', 'dead')),
    account_id           TEXT REFERENCES accounts(account_id),
    created_at           INTEGER NOT NULL,
    last_checked_at      INTEGER,
    consecutive_failures INTEGER NOT NULL DEFAULT 0
);

INSERT OR IGNORE INTO proxy_pool(proxy_id, url, exit_ip, state, account_id, created_at)
SELECT e.egress_id, e.url, NULLIF(e.exit_ip, ''), 'in_use', a.account_id, e.created_at
FROM egress e
JOIN accounts a ON a.egress_id = e.egress_id
WHERE e.state = 'active' AND a.status <> 'off';
