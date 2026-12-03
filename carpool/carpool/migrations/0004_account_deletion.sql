-- 注销：等待期到点之后把身份抹掉，登录判定要认这个字段。
--
-- 加一列而不是复用 `status='banned'`：**「被封」和「自己注销了」是两件事**，
-- 后台要分得开——一个是我们要处置的人，一个是不该再打扰的人。
-- 复用的话，注销掉的人在后台看起来和违规被封的人一模一样。
ALTER TABLE users ADD COLUMN deleted_at INTEGER NOT NULL DEFAULT 0;

-- 登录判定要认它。不认的话，一个注销后残留的会话（比如注销那一刻正在
-- 写的一行）还能继续用；而 `resolve_on` 只看 status='active'，
-- 被抹掉的用户恰恰还是 active。
CREATE INDEX IF NOT EXISTS idx_users_deleted ON users(deleted_at);
