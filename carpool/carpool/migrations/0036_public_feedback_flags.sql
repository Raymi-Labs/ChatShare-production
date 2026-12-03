-- Additive only: old public processes keep reading/writing pb_feedback unchanged.
-- is_test marks operator/acceptance tickets so reports never count them as users.
-- contact is optional, admin-detail only, and cleared 30 days after resolution.
ALTER TABLE pb_feedback ADD COLUMN is_test INTEGER NOT NULL DEFAULT 0 CHECK(is_test IN (0,1));
ALTER TABLE pb_feedback ADD COLUMN contact TEXT NOT NULL DEFAULT '';
ALTER TABLE pb_feedback ADD COLUMN resolved_at INTEGER;
-- Backfill test flags only from explicit operator markers; never from the bare word "测试".
UPDATE pb_feedback SET is_test=1 WHERE
 description LIKE '%运维合成测试%' OR description LIKE '%运维验收测试%' OR description LIKE '%发布验收测试%'
 OR description LIKE '%验收测试%' OR description LIKE '%合成测试%' OR description LIKE '%测试工单%'
 OR description LIKE '%此为测试%' OR description LIKE '%无需处理%' OR description LIKE '%不包含真实用户信息%'
 OR description LIKE '%不含用户隐私%' OR description LIKE '%【运维测试】%';
UPDATE pb_feedback SET resolved_at=updated_at WHERE status='resolved';
CREATE INDEX pb_feedback_contact_expiry ON pb_feedback(resolved_at) WHERE contact<>'';
