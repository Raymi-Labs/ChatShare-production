CREATE TABLE pool_archive (
    resource TEXT NOT NULL CHECK (resource IN ('accounts','proxies')),
    target TEXT NOT NULL,
    archived_at INTEGER NOT NULL,
    PRIMARY KEY (resource,target)
);
