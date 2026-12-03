-- 请求日志：7 天，按请求号把业务站和镜像两边连起来。
--
-- 为什么要落库而不是只打 stdout：用户报障时手里是一个请求号，
-- 而 `docker logs` 不能按字段检索、还会被轮转。更要紧的是——一次「发送失败」
-- 在业务站是一行「他点了进入聊天」，在镜像那边是另一行「上游回了 429」，
-- 只有同一条 request_id 才能把它们连成一个故事。
--
-- **不存正文、不存请求体**：那里面有密码、票据、对话内容。
-- 这张表要是开始记内容，它就变成了整个库里最敏感的东西——而它本来
-- 只需要回答「哪一步失败了」。
CREATE TABLE IF NOT EXISTS request_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  at         INTEGER NOT NULL,
  -- 'site'（业务站）或 'mirror'（镜像通过内部接口写回来的发送结局）
  source     TEXT NOT NULL,
  -- 用户能念给客服的那个号。业务站生成、随响应头下发，镜像沿用同一个。
  request_id TEXT NOT NULL DEFAULT '',
  actor      TEXT NOT NULL DEFAULT '',
  action     TEXT NOT NULL,
  ok         INTEGER NOT NULL,
  ms         INTEGER NOT NULL DEFAULT 0,
  detail     TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_reqlog_at ON request_log(at DESC);
CREATE INDEX IF NOT EXISTS idx_reqlog_rid ON request_log(request_id);
CREATE INDEX IF NOT EXISTS idx_reqlog_bad ON request_log(ok, at DESC);
