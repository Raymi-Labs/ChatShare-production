CREATE TABLE public_slots (
 slot_id TEXT PRIMARY KEY, name TEXT NOT NULL, tiers TEXT NOT NULL,
 exclusive INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'managed',
 state TEXT NOT NULL DEFAULT 'provisioning', revision INTEGER NOT NULL DEFAULT 1,
 proxy_url TEXT NOT NULL DEFAULT '', proxy_trusted INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE TABLE public_slot_operations (
 id TEXT PRIMARY KEY, slot_id TEXT NOT NULL REFERENCES public_slots(slot_id),
 actor TEXT NOT NULL, request_key TEXT NOT NULL, action TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued', payload TEXT NOT NULL DEFAULT '{}',
 error TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, finished_at INTEGER NOT NULL DEFAULT 0,
 UNIQUE(actor,request_key)
);
CREATE UNIQUE INDEX public_slot_one_operation ON public_slot_operations(slot_id) WHERE state IN ('queued','running');
CREATE TABLE public_slot_paused_accounts (
 slot_id TEXT NOT NULL, account_id TEXT NOT NULL, prior_status TEXT NOT NULL,
 PRIMARY KEY(slot_id,account_id)
);
