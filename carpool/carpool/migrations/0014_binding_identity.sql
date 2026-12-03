-- seat_bindings.id is AUTOINCREMENT: b-<id> is immutable and never reused.
-- Resolve historical ownership using user AND the binding's time interval.
ALTER TABLE conversations ADD COLUMN binding_id TEXT NOT NULL DEFAULT '';
UPDATE conversations SET binding_id=COALESCE((
    SELECT 'b-' || b.id FROM seat_bindings b
    JOIN entitlements e ON e.entitlement_id=b.entitlement_id
    WHERE b.account_id=conversations.account_id AND b.seat=conversations.seat
      AND e.user_id=conversations.user_id AND b.assigned_at<=conversations.created_at
      AND (b.released_at=0 OR b.released_at>=conversations.created_at)
    ORDER BY b.id DESC LIMIT 1
), '');
ALTER TABLE entry_tickets ADD COLUMN binding_id TEXT NOT NULL DEFAULT '';
ALTER TABLE usage_counters ADD COLUMN binding_id TEXT NOT NULL DEFAULT '';
UPDATE usage_counters SET binding_id=COALESCE((
    SELECT 'b-' || b.id FROM seat_bindings b
    WHERE b.account_id=usage_counters.account_id AND b.seat=usage_counters.seat
      AND b.state IN ('active','retained') AND b.assigned_at<=usage_counters.updated_at
    ORDER BY b.id DESC LIMIT 1
), '');
ALTER TABLE users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE entry_tickets ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE entry_tickets ADD COLUMN session_ref TEXT NOT NULL DEFAULT '';
CREATE TABLE mirror_outbox (
    binding_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    seat TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
