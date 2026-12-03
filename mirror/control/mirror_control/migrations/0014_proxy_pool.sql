CREATE TABLE proxy_pool (
    proxy_id  TEXT    PRIMARY KEY,
    url       TEXT    NOT NULL,
    label     TEXT    NOT NULL DEFAULT '',
    state     TEXT    NOT NULL DEFAULT 'available'
                      CHECK(state IN ('available', 'in_use')),
    account_id TEXT   NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
