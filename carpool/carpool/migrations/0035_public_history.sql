-- Additive only: old public processes can keep reading/writing existing tables.
CREATE INDEX pb_content_owner ON pb_content(owner_id,created_at);
CREATE INDEX pb_leases_visitor_history ON pb_leases(visitor_hash,account_id);
CREATE INDEX pb_tickets_lease_history ON pb_tickets(lease_id,used_at);
CREATE TABLE pb_conversation_titles (
 account_id TEXT NOT NULL,
 content_id TEXT NOT NULL,
 title TEXT NOT NULL DEFAULT '',
 activity_at INTEGER NOT NULL,
 PRIMARY KEY(account_id,content_id),
 FOREIGN KEY(account_id,content_id) REFERENCES pb_content(account_id,content_id)
);
-- pb_content also owns files. Only a verified task conversation is backfilled.
INSERT INTO pb_conversation_titles(account_id,content_id,activity_at)
 SELECT p.account_id,p.content_id,MAX(t.started_at) FROM pb_tasks t
 JOIN pb_leases l USING(lease_id)
 JOIN pb_content p ON p.account_id=l.account_id AND p.owner_id=l.owner_id
  AND p.content_id=t.conversation_id
 WHERE t.conversation_id<>'' AND t.kind IN ('chat','research')
 GROUP BY p.account_id,p.content_id;
