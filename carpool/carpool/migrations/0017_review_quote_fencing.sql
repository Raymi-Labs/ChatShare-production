-- An upgrade price belongs to one exact financial history, including compensation.
CREATE TABLE upgrade_quotes (
  order_id TEXT PRIMARY KEY REFERENCES orders(order_id),
  entitlement_id TEXT NOT NULL REFERENCES entitlements(entitlement_id),
  rights_version TEXT NOT NULL,
  quoted_ends_at INTEGER NOT NULL
);
-- Money received without service fulfillment is durable and replay safe.
CREATE TABLE payment_settlements (
  order_id TEXT PRIMARY KEY REFERENCES orders(order_id),
  provider_txn TEXT NOT NULL UNIQUE,
  amount_minor INTEGER NOT NULL,
  reason TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'refund_required',
  created_at INTEGER NOT NULL
);
