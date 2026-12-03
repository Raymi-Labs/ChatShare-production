-- 号池健康（2026-10-17）。
--
-- **只发现、记录、高亮**：这一区的表里没有「自动换号」的任何字段。
-- 用户明确要的是「看 + 手动触发低风险动作」，自动处置是另一个决定。
--
-- 两张表分开的理由和订单与订单日志一样：
--   * `account_health` 是**现在**——一页表格只读它，不扫历史；
--   * `account_health_events` 是**怎么走到现在的**——「这个号是从什么时候
--     开始不对的」只能从历史回答，而它是排查的第一个问题。
CREATE TABLE IF NOT EXISTS account_health (
    account_id      TEXT PRIMARY KEY,
    state           TEXT NOT NULL,
    page_status     INTEGER NOT NULL DEFAULT 0,
    api_status      INTEGER NOT NULL DEFAULT 0,
    signed_in       INTEGER NOT NULL DEFAULT 0,
    exit_ip         TEXT NOT NULL DEFAULT '',
    detail          TEXT NOT NULL DEFAULT '',
    -- 连续几次不是 ok。`anonymous_credential` 和 `soft_limited` 的区别就是它：
    -- 一次匿名可能只是文档被降级了，连续三次才说明凭据本身不够。
    consecutive_bad INTEGER NOT NULL DEFAULT 0,
    checked_at      INTEGER NOT NULL DEFAULT 0,
    next_due_at     INTEGER NOT NULL DEFAULT 0,
    last_ok_at      INTEGER NOT NULL DEFAULT 0
);

-- 调度器按它挑「谁该探了」。
CREATE INDEX IF NOT EXISTS idx_health_due ON account_health(next_due_at);

CREATE TABLE IF NOT EXISTS account_health_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  TEXT NOT NULL,
    state       TEXT NOT NULL,
    page_status INTEGER NOT NULL DEFAULT 0,
    api_status  INTEGER NOT NULL DEFAULT 0,
    exit_ip     TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_health_events
    ON account_health_events(account_id, created_at DESC);
