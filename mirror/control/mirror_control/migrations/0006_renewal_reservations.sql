CREATE TABLE commerce_renewal_reservations (
 reservation_id TEXT PRIMARY KEY REFERENCES commerce_reservations(reservation_id),
 grant_id TEXT NOT NULL REFERENCES commerce_grants(grant_id),
 expected_expires_at INTEGER NOT NULL
);
CREATE INDEX commerce_renewal_grant ON commerce_renewal_reservations(grant_id);
