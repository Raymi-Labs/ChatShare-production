-- 号池、会话台账、公告、审计、待办：从「一个账号三个座」到「多账号、按车型分座」
--
-- 这一份是本期唯一的结构性改动，其余都是在它上面加页面。
--
-- 三件值得写下来的事：
--
-- 一、**不再有 `cars` 表。** 计划里列过一张「号上的车」（account_id + vehicle），
--     但车没有任何自己的属性——它的身份就是账号本身，车型记在席位绑定上（见下）。
--     多一张表只会多一个能和真相不一致的地方。
--
-- 二、**车型沿用 `seats`，不加 `vehicle` 列。** 车能装几个人就是车型
--     （5 人车 = 5，独享 = 1），`offers.seats` 和 `orders.seats` 已经是这个意思。
--     再造一个同义的列，两者迟早会不一致。只有 `seat_bindings` 需要新列，
--     因为它原来记的是「镜像认的席位号」，没有车型。
--
-- 三、**订单的退款是另一条轴，不是状态机的一格。** 计划里写「status 增
--     refunding/refunded」，但 SQLite 改 CHECK 约束只能重建整张表，而订单表
--     被 `entitlements.source_order_id` 引用着——重建要在关掉外键约束的情况下做，
--     在一个已经有真实订单的库上，这是为了一个可以避免的改动去冒一次数据风险。
--     而且「已付款」和「已退款」本来就是两件事：一笔订单可以既是 paid 又是
--     refunded。所以退款单独一列，订单状态由两列共同决定。

-- 退款：记时间和金额，不动 `status`。
-- 「已付款」和「已退款」是两条轴——一笔订单可以两者都是，而把它塞进
-- `status` 的枚举里，就需要重建整张 orders 表（SQLite 改不了 CHECK），
-- 而 orders 被 `entitlements.source_order_id` 引用着。
-- 重算到期时间时跳过已退款的订单（`entitlements.replay_on`），
-- 所以退掉中间那一笔，剩几笔就按几笔算，不需要为退款写特例。
ALTER TABLE orders ADD COLUMN refunded_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN refunded_minor INTEGER NOT NULL DEFAULT 0;

-- 保留期现在**按订单存**，不再是一个全局常量。
-- 新订单统一 3 天；迁移来的旧订单是 1/3/6 天（按它买的是 7/30/90 天卡），
-- 而「90 天订单仍然是 6 天」这条是 PRD 11 明确要求不能缩水的。
-- 0 的意思是「用当前规则」，所以新行不需要显式写 3。
ALTER TABLE entitlements ADD COLUMN retention_days INTEGER NOT NULL DEFAULT 0;

-- 迁移台账取代了原来那个只有一行、没有任何分支读它的 `schema_version`。
-- 它记录的版本信息现在由 `schema_migrations` 承担。
DROP TABLE IF EXISTS schema_version;

-- ---------------------------------------------------------------- 出口

-- 上游号从哪个地址出去。**同一个号的所有用户必须走同一个出口**（PRD 08）：
-- 一个账号在几分钟内从多个国家登录，是封号信号里最明显的那种。
CREATE TABLE IF NOT EXISTS egress (
  egress_id    TEXT PRIMARY KEY,
  -- socks5://host:port 或 http://host:port；空串表示直连。
  url          TEXT NOT NULL DEFAULT '',
  label        TEXT NOT NULL DEFAULT '',
  -- 一个出口挂几个号。PRD Q71 定的是 3：再多，几个号就被同一个地址绑在一起，
  -- 一个出事会带着其他的。
  max_accounts INTEGER NOT NULL DEFAULT 3,
  state        TEXT NOT NULL DEFAULT 'active'
               CHECK (state IN ('active', 'paused', 'off')),
  created_at   INTEGER NOT NULL,
  note         TEXT NOT NULL DEFAULT ''
);

-- ---------------------------------------------------------------- 上游号

CREATE TABLE IF NOT EXISTS accounts (
  -- 上游自己的 account id（`dd4588db-…`），不是我们编的号。
  -- 用它是因为它出现在上游的响应里，对账时能直接对上。
  account_id   TEXT PRIMARY KEY,
  tier         TEXT NOT NULL CHECK (tier IN ('free', 'plus', 'pro')),
  -- 这个号干什么用的：卖钱的、公益车队的、下线的。
  -- 和 `status` 分开，因为「下线」有两种意思——不再接新人是 paused，
  -- 彻底不用了是 purpose='off'。
  purpose      TEXT NOT NULL CHECK (purpose IN ('paid', 'free', 'off')),
  -- 健康的判定本期由管理员手动设；三态自动判定后补。
  status       TEXT NOT NULL DEFAULT 'active'
               CHECK (status IN ('active', 'paused', 'off')),
  egress_id    TEXT REFERENCES egress(egress_id),
  -- 浏览器指纹的种子。同一个号固定用它，换号才换（PRD 08）。
  fingerprint  TEXT NOT NULL DEFAULT '',
  -- 独享号：只有一个用户，不再接任何人。空 = 拼车。
  exclusive_user TEXT REFERENCES users(user_id),
  created_at   INTEGER NOT NULL,
  note         TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_accounts_pickup
  ON accounts(tier, purpose, status);

-- 凭据是版本化的：更新是**新增一行**，不是覆盖。理由是排查——
-- 「这个号昨天还能用，今天不行了」要先答「中间换过凭据吗」。
-- **只存服务器**：后台要显示它得重新输管理员密码。
CREATE TABLE IF NOT EXISTS account_credentials (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id    TEXT NOT NULL REFERENCES accounts(account_id),
  version       INTEGER NOT NULL,
  session_token TEXT NOT NULL DEFAULT '',
  access_token  TEXT NOT NULL DEFAULT '',
  -- 采集时的 cookie jar，JSON。镜像出网时整包带上。
  jar           TEXT NOT NULL DEFAULT '{}',
  user_agent    TEXT NOT NULL DEFAULT '',
  created_at    INTEGER NOT NULL,
  UNIQUE (account_id, version)
);

-- ---------------------------------------------------------------- 会话归属

-- 取代镜像侧的 `state/seats.json`。归属必须由**看得见创建过程的那一方**写下，
-- 而那是镜像；所以这张表是镜像写、业务站读（换号、释放时用）。
--
-- **不存正文**（PRD Q56）：标题、时间、归属、可写还是只读，就这些。
CREATE TABLE IF NOT EXISTS conversations (
  conv_id      TEXT PRIMARY KEY,
  user_id      TEXT NOT NULL REFERENCES users(user_id),
  account_id   TEXT NOT NULL,
  seat         TEXT NOT NULL,
  title        TEXT NOT NULL DEFAULT '',
  -- 换号之后，原号上的对话对这个人只读（PRD 05 Q53）。
  mode         TEXT NOT NULL DEFAULT 'writable'
               CHECK (mode IN ('writable', 'readonly', 'unavailable')),
  created_at   INTEGER NOT NULL,
  last_seen_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_conv_account ON conversations(account_id, seat);

-- 取代镜像侧的 `state/usage.json`。按账号分区：换号之后新号的额度是新的。
CREATE TABLE IF NOT EXISTS usage_counters (
  account_id TEXT NOT NULL,
  seat       TEXT NOT NULL,
  feature    TEXT NOT NULL,
  -- 上游的重置窗口。它一变，这一行的计数就该从头算。
  window_key TEXT NOT NULL DEFAULT '',
  used       INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (account_id, seat, feature, window_key)
);

-- 席位绑定：加两个字段。
--   account_id —— 席位号是**按账号作用域**的（每个号都有自己的 seat-1）。
--   vehicle    —— 这个人买的是几人的车。
ALTER TABLE seat_bindings ADD COLUMN account_id TEXT NOT NULL DEFAULT '';
ALTER TABLE seat_bindings ADD COLUMN vehicle INTEGER NOT NULL DEFAULT 0;

-- ---------------------------------------------------------------- 公告

CREATE TABLE IF NOT EXISTS announcements (
  announcement_id TEXT PRIMARY KEY,
  title           TEXT NOT NULL,
  body            TEXT NOT NULL,
  -- draft 只有管理员看得见；published 才上台面。
  state           TEXT NOT NULL DEFAULT 'draft'
                  CHECK (state IN ('draft', 'published', 'withdrawn')),
  -- 两条置顶规则：公告板顶部，以及 Dashboard 上那条横幅。
  pinned          INTEGER NOT NULL DEFAULT 0,
  banner          INTEGER NOT NULL DEFAULT 0,
  created_at      INTEGER NOT NULL,
  published_at    INTEGER NOT NULL DEFAULT 0,
  withdrawn_at    INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_ann_pub ON announcements(state, published_at DESC);

-- 读过没有。按用户记，登录后不再出现。
CREATE TABLE IF NOT EXISTS announcement_reads (
  announcement_id TEXT NOT NULL REFERENCES announcements(announcement_id),
  user_id         TEXT NOT NULL REFERENCES users(user_id),
  read_at         INTEGER NOT NULL,
  PRIMARY KEY (announcement_id, user_id)
);

-- ---------------------------------------------------------------- 补时与审计

-- 手动补时的账本，**永久保留**。和订单分开：它不是一笔钱，
-- 但它同样改变到期时间，而到期时间是从流水重算的——
-- 所以补时也必须是一条能被重放的流水，否则下次重算就把它抹掉了。
CREATE TABLE IF NOT EXISTS compensations (
  compensation_id TEXT PRIMARY KEY,
  entitlement_id  TEXT NOT NULL REFERENCES entitlements(entitlement_id),
  seconds         INTEGER NOT NULL,
  reason          TEXT NOT NULL,
  operator        TEXT NOT NULL DEFAULT '',
  created_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_comp_ent ON compensations(entitlement_id, created_at);

-- 管理员每一次改数据留一行。保留 30 天（design-v2 08）。
-- 记的是「谁、什么时候、动了什么」，不是请求体。
CREATE TABLE IF NOT EXISTS audit_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  actor      TEXT NOT NULL DEFAULT '',
  action     TEXT NOT NULL,
  target     TEXT NOT NULL DEFAULT '',
  detail     TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_events(created_at DESC);

-- 待人工处理。自动化后补的这一期，先由它把「卡住的事」集中起来：
-- 凭据失效、无车可换、关单后到账、重复扣款。
CREATE TABLE IF NOT EXISTS ops_queue (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  kind       TEXT NOT NULL,
  -- 关联对象（order_id / account_id / user_id），按 kind 解释。
  ref        TEXT NOT NULL DEFAULT '',
  detail     TEXT NOT NULL DEFAULT '',
  state      TEXT NOT NULL DEFAULT 'open'
             CHECK (state IN ('open', 'done', 'ignored')),
  created_at INTEGER NOT NULL,
  closed_at  INTEGER NOT NULL DEFAULT 0,
  closed_by  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_ops_open ON ops_queue(state, created_at);

-- ---------------------------------------------------------------- 注销等待期

-- 注销：输密码 + 确认词，立即退出所有设备，进入等待期，期间可以撤销
-- （PRD 07 Q66）。等待期天数沿用老代码的公式：
-- min(max(付费天数 // 7, 7), 15)。
CREATE TABLE IF NOT EXISTS deletion_requests (
  user_id     TEXT PRIMARY KEY REFERENCES users(user_id),
  -- 撤销链接里的令牌。它就是「拿到就等于是你」的东西，所以只存摘要。
  token_hash  TEXT NOT NULL,
  due_at      INTEGER NOT NULL,
  created_at  INTEGER NOT NULL,
  cancelled_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_deletion_due ON deletion_requests(cancelled_at, due_at);
