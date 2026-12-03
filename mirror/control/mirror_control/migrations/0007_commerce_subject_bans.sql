CREATE TABLE commerce_subject_bans (
    client_id TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    banned_at INTEGER NOT NULL,
    PRIMARY KEY (client_id, subject_ref)
);
