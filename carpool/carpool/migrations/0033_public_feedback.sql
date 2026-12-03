CREATE TABLE pb_feedback (
 id TEXT PRIMARY KEY,
 visitor_hash TEXT NOT NULL REFERENCES pb_visitors(visitor_hash),
 request_key TEXT NOT NULL,
 description TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','working','resolved')),
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
 UNIQUE(visitor_hash,request_key)
);
CREATE INDEX pb_feedback_owner ON pb_feedback(visitor_hash,created_at);
CREATE INDEX pb_feedback_status ON pb_feedback(status,created_at);
CREATE TABLE pb_feedback_images (
 id TEXT PRIMARY KEY,
 ticket_id TEXT NOT NULL REFERENCES pb_feedback(id),
 mime TEXT NOT NULL, data BLOB NOT NULL
);
CREATE INDEX pb_feedback_image_ticket ON pb_feedback_images(ticket_id);
