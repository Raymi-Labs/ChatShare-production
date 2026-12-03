-- 独立的管理员登录（2026-10-17）。
--
-- 在这之前，后台复用乘客的邮箱密码登录，靠 users.is_admin 一个标记区分。
-- 用户明确要求改成独立的管理员账号密码：一个人、一套凭据、和乘客账号完全分开。
--
-- 所以这不是「再加一个标记」，是另一张表。理由不是洁癖：
-- 管理员的密码轮换、状态、会话都不该和某个乘客账号绑在一起——
-- 一个乘客账号被注销/封禁/删号时，后台权限不该跟着一起消失或留下；
-- 审计里的 actor 也不该是一条能伪装成乘客的邮箱。
CREATE TABLE IF NOT EXISTS admins (
    admin_id      TEXT PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active',
    created_at    INTEGER NOT NULL,
    last_login_at INTEGER NOT NULL DEFAULT 0
);

-- 独立的一族会话。`cs_sid` 与 `admin_sid` 互不承认：
-- 拿到乘客 cookie 的人在后台仍然是未登录。
CREATE TABLE IF NOT EXISTS admin_sessions (
    sid        TEXT PRIMARY KEY,
    admin_id   TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT '',
    ip_digest  TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_admin_sessions_admin
    ON admin_sessions(admin_id, expires_at);
