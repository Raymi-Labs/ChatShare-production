-- Additive state for the single authoritative public mirror recovery process.
CREATE TABLE pb_recovery_observer (
 id INTEGER PRIMARY KEY CHECK(id=1),
 boot_at INTEGER NOT NULL,
 seen_at INTEGER NOT NULL
);
