-- ChatShare 拼车业务后端 · 第一期
--
-- 三条贯穿全表的约定：
--   钱是整数分，时间是 UTC 整数秒，幂等靠 UNIQUE 约束而不靠应用层判重。
--
-- 还有一条更重要的，它决定了下面一半的表长什么样：
--   **余额和到期时间永不直接存，从流水重算。**
-- 到期时间是「把这个用户的已付款订单按时间顺序走一遍」算出来的，不是一个
-- 被反复 UPDATE 的字段。退款、乱序续费、补时交错因此都不需要特例——
-- 重算一遍就是对的。`entitlements.ends_at` 是那次重算的**结果缓存**，
-- 任何时候都能从 `orders` 重建。

CREATE TABLE IF NOT EXISTS schema_version (
  version    INTEGER PRIMARY KEY,
  applied_at INTEGER NOT NULL
);

-- ---------------------------------------------------------------- 用户与会话

CREATE TABLE IF NOT EXISTS users (
  user_id       TEXT PRIMARY KEY,
  email         TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  -- active / banned。没有 unverified：未验证的用户也能登录，
  -- 只是拿不到权益——把「能不能进门」和「验证没验证」分开，
  -- 否则用户注册完回来就被挡在外面，而他要的那封邮件可能还在路上。
  status        TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'banned')),
  verified_at   INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

-- 会话是**库里的一行**，不是签名令牌。
-- 代价是每个请求一次查询；换来的是「立刻吊销」只需要写一行，
-- 不需要密钥轮换，也不需要一个「失效列表」去追签名令牌。
CREATE TABLE IF NOT EXISTS sessions (
  sid            TEXT PRIMARY KEY,
  user_id        TEXT NOT NULL REFERENCES users(user_id),
  user_agent     TEXT NOT NULL DEFAULT '',
  ip_digest      TEXT NOT NULL DEFAULT '',
  created_at     INTEGER NOT NULL,
  -- 30 天滑动：有活动就往后推。写入有节流，见 session.py。
  last_seen      INTEGER NOT NULL,
  expires_at     INTEGER NOT NULL,
  revoked_at     INTEGER NOT NULL DEFAULT 0,
  revoked_reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, last_seen DESC);

-- 登录记录**包括失败的**。用户问「是不是有人登我的号」时，
-- 只有成功记录是答不了的。
CREATE TABLE IF NOT EXISTS login_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  email      TEXT NOT NULL,
  ok         INTEGER NOT NULL,
  reason     TEXT NOT NULL DEFAULT '',
  user_agent TEXT NOT NULL DEFAULT '',
  ip_digest  TEXT NOT NULL DEFAULT '',
  at         INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_login_email ON login_events(email, at DESC);

CREATE TABLE IF NOT EXISTS email_tokens (
  token      TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(user_id),
  kind       TEXT NOT NULL CHECK (kind IN ('verify', 'reset')),
  expires_at INTEGER NOT NULL,
  -- 一次性：用过就写上时间，不删行。删了就答不了「这个链接是不是已经用过」。
  used_at    INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tokens_user ON email_tokens(user_id, kind, created_at DESC);

-- ---------------------------------------------------------------- 商品与订单

-- 商品表是**运行时真相**，源码里的价格只是种子。
-- 改价是改库，不是发版——否则每次调价都要重新部署。
CREATE TABLE IF NOT EXISTS offers (
  -- 人看得懂的 id（`plus-3-30d`），故意不用随机 id：
  -- 它会出现在日志和运维 SQL 里，可读比不可枚举重要。
  offer_id    TEXT PRIMARY KEY,
  tier        TEXT NOT NULL CHECK (tier IN ('plus', 'pro')),
  seats       INTEGER NOT NULL,
  days        INTEGER NOT NULL,
  price_minor INTEGER NOT NULL,
  listed      INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS orders (
  order_id       TEXT PRIMARY KEY,
  user_id        TEXT NOT NULL REFERENCES users(user_id),
  offer_id       TEXT NOT NULL REFERENCES offers(offer_id),
  kind           TEXT NOT NULL CHECK (kind IN ('purchase', 'renewal')),
  -- 这笔订单动的是哪张权益。**必须有。**
  -- 没有它就答不了「这张权益为什么是现在这个到期时间」，而权益要能
  -- 永久逐笔解释——日志只留 7 天，账不能。
  entitlement_id TEXT REFERENCES entitlements(entitlement_id),
  tier           TEXT NOT NULL,
  seats          INTEGER NOT NULL,
  days           INTEGER NOT NULL,
  amount_minor   INTEGER NOT NULL,
  status         TEXT NOT NULL
                 CHECK (status IN ('pending', 'paid', 'closed')),
  provider       TEXT NOT NULL DEFAULT '',
  provider_txn   TEXT NOT NULL DEFAULT '',
  created_at     INTEGER NOT NULL,
  paid_at        INTEGER NOT NULL DEFAULT 0,
  closed_at      INTEGER NOT NULL DEFAULT 0,
  -- 下单即占座，避免并发超卖：待支付的订单也算占用。
  hold_seat      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, created_at);

-- **同一笔渠道流水只能落一次**，靠这个索引，不靠应用层判重。
-- 渠道重发回调是常态，判重写在代码里总有一条路径绕过去。
CREATE UNIQUE INDEX IF NOT EXISTS uniq_orders_txn
  ON orders(provider, provider_txn) WHERE provider_txn <> '';

-- ---------------------------------------------------------------- 权益与席位

CREATE TABLE IF NOT EXISTS entitlements (
  entitlement_id  TEXT PRIMARY KEY,
  user_id         TEXT NOT NULL REFERENCES users(user_id),
  tier            TEXT NOT NULL,
  seats           INTEGER NOT NULL,
  source_order_id TEXT NOT NULL REFERENCES orders(order_id),
  starts_at       INTEGER NOT NULL,
  -- 这两个都是**重算的结果缓存**，随时能从 orders 重建。
  ends_at         INTEGER NOT NULL,
  retained_until  INTEGER NOT NULL,
  state           TEXT NOT NULL
                  CHECK (state IN ('active', 'expired', 'revoked')),
  created_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ent_user ON entitlements(user_id, ends_at DESC);
CREATE INDEX IF NOT EXISTS idx_ent_expiry ON entitlements(state, ends_at);

-- 席位绑定是**只追加**的：没有 UPDATE，没有 DELETE。
-- 「他现在坐哪」是一个查询（最后一行 active/retained），而不是一个字段。
-- 好处是「他为什么坐这里」永远答得出来——整条历史都在。
CREATE TABLE IF NOT EXISTS seat_bindings (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  entitlement_id TEXT NOT NULL REFERENCES entitlements(entitlement_id),
  -- 镜像认的那个席位号：seat-1 / seat-2 / seat-3。
  -- 格式不能改——镜像的归属表和用量表都按它存。
  seat           TEXT NOT NULL,
  state          TEXT NOT NULL
                 CHECK (state IN ('active', 'retained', 'released')),
  reason         TEXT NOT NULL DEFAULT 'assign',
  assigned_at    INTEGER NOT NULL,
  released_at    INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_seats_ent ON seat_bindings(entitlement_id, state);
CREATE INDEX IF NOT EXISTS idx_seats_seat ON seat_bindings(seat, state);

-- ---------------------------------------------------------------- 进入聊天

-- 一次性票据。它做两件事，都不能让客户端代劳：
--   1. 在聊天域建立登录态（两个域名、两个进程）
--   2. **把席位绑在服务端**——没有它，聊天域只能相信客户端报上来的席位号，
--      那等于用户可以自己挑要坐谁的位子
--
-- 60 秒：它在 URL 里，会进浏览器历史，也可能进 Referer。
-- 窗口要短到「够跳一次」，不是「够用一会儿」。
CREATE TABLE IF NOT EXISTS entry_tickets (
  ticket     TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(user_id),
  seat       TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  -- 一次性靠这一列的原子写入（UPDATE ... WHERE used_at = 0 看 rowcount），
  -- 不靠「先查再写」——并发下先查再写会漏。
  used_at    INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tickets_expiry ON entry_tickets(expires_at);
