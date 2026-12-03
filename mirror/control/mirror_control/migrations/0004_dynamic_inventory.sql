CREATE TABLE commerce_inventory (
 account_id TEXT PRIMARY KEY REFERENCES accounts(account_id),
 generation INTEGER NOT NULL DEFAULT 0,
 enrolled_at INTEGER NOT NULL
);
INSERT INTO commerce_inventory(account_id,enrolled_at) SELECT account_id,updated_at FROM commerce_policies;
CREATE TABLE commerce_reservation_assignments (
 reservation_id TEXT PRIMARY KEY REFERENCES commerce_reservations(reservation_id),
 generation INTEGER NOT NULL
);
INSERT INTO commerce_reservation_assignments SELECT reservation_id,0 FROM commerce_reservations;
CREATE TABLE commerce_inventory_migrations (
 migration_id TEXT PRIMARY KEY,
 state TEXT NOT NULL,
 manifest TEXT NOT NULL,
 updated_at INTEGER NOT NULL
);
