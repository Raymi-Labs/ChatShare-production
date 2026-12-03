-- Additive registry: numbers belong to an upstream account, never to its slot.
CREATE TABLE pb_account_names (
 number INTEGER PRIMARY KEY AUTOINCREMENT,
 account_id TEXT NOT NULL UNIQUE REFERENCES accounts(account_id)
);
INSERT INTO pb_account_names(account_id)
 SELECT account_id FROM accounts a WHERE tier IN ('free','plus','pro') AND
   (purpose<>'off' OR EXISTS (SELECT 1 FROM pb_leases l WHERE l.account_id=a.account_id))
 ORDER BY created_at,account_id;
-- Only pre-migration visitors receive the one-time transition. New visitors do not.
CREATE TABLE pb_directory_transition (
 visitor_hash TEXT PRIMARY KEY REFERENCES pb_visitors(visitor_hash) ON DELETE CASCADE,
 shown_at INTEGER NOT NULL DEFAULT 0
);
INSERT INTO pb_directory_transition(visitor_hash) SELECT visitor_hash FROM pb_visitors;
-- The directory has no queue. Release old holds without deleting email archives.
UPDATE pb_queue SET state='cancelled',account_id=NULL,mail_kind='',mail_locked=0
 WHERE state IN ('pending','waiting','reserved');
