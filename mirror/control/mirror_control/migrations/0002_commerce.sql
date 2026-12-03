CREATE TABLE commerce_policies(account_id TEXT PRIMARY KEY REFERENCES accounts(account_id), pool_policy TEXT NOT NULL CHECK(pool_policy IN ('shared_5','shared_3','exclusive')), updated_at INTEGER NOT NULL);
CREATE TABLE commerce_reservations(reservation_id TEXT PRIMARY KEY,client_id TEXT NOT NULL,subject_ref TEXT NOT NULL,tier TEXT NOT NULL,pool_policy TEXT NOT NULL,duration_seconds INTEGER NOT NULL,account_id TEXT NOT NULL REFERENCES accounts(account_id),reserved_until INTEGER NOT NULL,state TEXT NOT NULL,grant_id TEXT,created_at INTEGER NOT NULL);
CREATE INDEX commerce_hold_capacity ON commerce_reservations(account_id,state,reserved_until);
CREATE TABLE commerce_grants(grant_id TEXT PRIMARY KEY REFERENCES pb_leases(lease_id),pool_policy TEXT NOT NULL,retain_until INTEGER NOT NULL);
CREATE TABLE commerce_requests(client_id TEXT NOT NULL,kind TEXT NOT NULL,request_key TEXT NOT NULL,body TEXT NOT NULL,result_id TEXT NOT NULL,result_json TEXT,PRIMARY KEY(client_id,kind,request_key));
