-- 账本事件日志（I8）。
--
-- 与 `event_log.py:SCHEMA` 是同一条定义。放成迁移文件而不是运行时
-- `executescript`：`executescript` 会先提交，把写事务切掉，一条 reserve
-- 就不再是原子的——"扣了位子但没有事件"正是 I8 要排除的那种账。
CREATE TABLE IF NOT EXISTS ledger_events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id  TEXT    NOT NULL,
    kind        TEXT    NOT NULL,
    account_id  TEXT    NOT NULL,
    seat        TEXT    NOT NULL,
    payload     TEXT    NOT NULL,
    at          REAL    NOT NULL,
    UNIQUE (request_id, kind)
);
CREATE INDEX IF NOT EXISTS ledger_events_account ON ledger_events (account_id, seq);
