-- 管理员、以及管理动作的痕迹。

-- 管理员就是 users 上的一个标记。
--
-- 不做「后台访问保护」（IP 白名单 / 二次验证 / 独立密码）——那是用户明确
-- 排除的一项。但**不等于后台不用登录**：它走的是同一套登录（邮箱 + 密码），
-- 只是多这一个标记。所以给某人后台权限是改一行，撤销也是改一行，
-- 而撤销之后他下一次请求就被挡在外面（每个请求都查这一列）。
ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0;

-- 按「谁有权限」查是人手操作（授权/撤销），量极小，不需要索引；
-- 但审计要按时间和按对象查，两个方向都要。
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_events(target, created_at DESC);

-- 补时是流水，所以它要能被按权益求和（重算到期时间时用）。
CREATE INDEX IF NOT EXISTS idx_comp_ent_sum ON compensations(entitlement_id, compensation_id);
