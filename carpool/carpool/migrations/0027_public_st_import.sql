-- Additive registry: public-owned profiles survive read-only upstream metadata sync.
CREATE TABLE public_chrome_profiles (
 slot_id TEXT NOT NULL, profile_id TEXT NOT NULL, created_at INTEGER NOT NULL,
 PRIMARY KEY(slot_id,profile_id)
);
CREATE TABLE public_st_requests (
 admin_id TEXT NOT NULL, request_key TEXT NOT NULL, import_id TEXT NOT NULL REFERENCES chrome_imports(id),
 PRIMARY KEY(admin_id,request_key)
);
