CREATE TABLE pb_freeze_batches (
 batch_id TEXT PRIMARY KEY, t0 INTEGER NOT NULL,
 count INTEGER NOT NULL, remaining_seconds INTEGER NOT NULL,
 digest TEXT NOT NULL
);
CREATE TABLE pb_frozen_entitlements (
 entitlement_id TEXT PRIMARY KEY REFERENCES entitlements(entitlement_id),
 batch_id TEXT NOT NULL REFERENCES pb_freeze_batches(batch_id),
 original_ends_at INTEGER NOT NULL, original_state TEXT NOT NULL,
 remaining_seconds INTEGER NOT NULL CHECK(remaining_seconds>0),
 source_order_id TEXT NOT NULL REFERENCES orders(order_id)
);
