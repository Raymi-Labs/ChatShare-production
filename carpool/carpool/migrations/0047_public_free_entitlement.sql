CREATE TABLE pb_free_entitlements (
    subject      TEXT PRIMARY KEY,
    tier         TEXT NOT NULL DEFAULT 'plus',
    pool_policy  TEXT NOT NULL DEFAULT 'public_shared',
    created_at   INTEGER NOT NULL
);
