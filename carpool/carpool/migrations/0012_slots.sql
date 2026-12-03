-- 一账号一槽位（2026-10-17）。
--
-- 一个槽位 = 一台 VM + 一条出口 + 一个号，但有两个应用面：同一个号的会话以
-- **ST** 的形式服务 chatshare，以 **RT** 的形式服务中转站的渠道端。所以这一组
-- 列描述的是「这个号由哪台槽位供会话」，不是「这个号归属哪套系统」。
--
-- 会话仍然从 webchat 槽位导出成**普通凭据**（与既有导入路径同形），镜像那边
-- 一行都不用改：它只认识 jar/ST/UA/代理。槽位只是换了一种产生凭据的方式。
ALTER TABLE accounts ADD COLUMN slot_id TEXT NOT NULL DEFAULT '';
ALTER TABLE accounts ADD COLUMN slot_webchat TEXT NOT NULL DEFAULT '';
ALTER TABLE accounts ADD COLUMN slot_webchat_id TEXT NOT NULL DEFAULT '';
ALTER TABLE accounts ADD COLUMN slot_state TEXT NOT NULL DEFAULT '';
-- 中转站那一面的凭据。它和 ST 是同一个号的两种形态，不是两份账号。
ALTER TABLE accounts ADD COLUMN codex_rt TEXT NOT NULL DEFAULT '';
-- 「这个号现在是从哪一版槽位状态在服务」。每次导出会话 +1；镜像按凭据版本
-- 重建，而这里留着是为了排查「是哪一次导出之后开始不对的」。
ALTER TABLE accounts ADD COLUMN serving_revision INTEGER NOT NULL DEFAULT 0;

-- 一个槽位只能挂一个号，一个号也只能有一个槽位。空串表示没有绑定。
CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_slot
    ON accounts(slot_id) WHERE slot_id <> '';

-- 后台点一下「导出会话」/「绑定槽位」，宿主侧 worker 来兑现。
-- 业务站不能直接调 webchat（它们在宿主回环上，容器够不到）。
CREATE TABLE IF NOT EXISTS slot_jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'queued',
    detail      TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    started_at  INTEGER NOT NULL DEFAULT 0,
    finished_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_slot_jobs_state ON slot_jobs(state, id);
CREATE INDEX IF NOT EXISTS idx_slot_jobs_account ON slot_jobs(account_id, id DESC);
