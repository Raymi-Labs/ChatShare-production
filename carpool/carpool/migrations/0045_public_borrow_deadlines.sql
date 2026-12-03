ALTER TABLE pb_leases ADD COLUMN shared_expires_at INTEGER;

CREATE INDEX pb_leases_shared_deadline ON pb_leases(shared_expires_at)
 WHERE external=1 AND released_at IS NULL;

-- A return is recorded in the same transaction as every local end, regardless
-- of whether it comes from the visitor, the sweeper or slot administration.
CREATE TABLE pb_borrow_returns (
 lease_id TEXT PRIMARY KEY,
 due_at INTEGER NOT NULL
);
CREATE INDEX pb_borrow_returns_due ON pb_borrow_returns(due_at,lease_id);

-- Also recover recent returns written by the prior implementation. Shared
-- holds last at most 30 minutes from reservation, before local creation.
INSERT INTO pb_borrow_returns
 SELECT lease_id,released_at FROM pb_leases WHERE external=1 AND released_at IS NOT NULL
 AND created_at>unixepoch()-1800;

CREATE TRIGGER pb_enqueue_borrow_return AFTER UPDATE OF released_at ON pb_leases
 WHEN OLD.released_at IS NULL AND NEW.released_at IS NOT NULL AND NEW.external=1
BEGIN
 INSERT OR IGNORE INTO pb_borrow_returns VALUES (NEW.lease_id, NEW.released_at);
END;
