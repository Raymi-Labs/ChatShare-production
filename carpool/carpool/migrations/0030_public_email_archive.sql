-- Independent of short-lived queue rows; no foreign key/cascade to the queue.
CREATE TABLE pb_email_archive (
 email TEXT NOT NULL,
 tier TEXT NOT NULL CHECK(tier IN ('plus','pro')),
 first_submitted_at INTEGER NOT NULL,
 last_submitted_at INTEGER NOT NULL,
 confirmed_at INTEGER,
 last_cancelled_at INTEGER,
 notice_version TEXT NOT NULL CHECK(notice_version IN ('queue_only','queue_and_service_v1')),
 PRIMARY KEY(email,tier)
);
INSERT INTO pb_email_archive
 SELECT email,tier,min(created_at),max(created_at),max(confirmed_at),
 max(CASE WHEN state='cancelled' THEN expires_at END),'queue_only'
 FROM pb_queue GROUP BY email,tier;
