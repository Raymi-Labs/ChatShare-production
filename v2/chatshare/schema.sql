-- ChatShare 重建版 · 数据模型
--
-- 三条原则（方案第 2 章）：
--   1. 余额不直接改，靠流水算出来
--   2. 同一件事只有一个家
--   3. 账本（本库，永久）与日志（另一处，7 天）分开
--
-- 约定：
--   * 金额一律用「分」存整数；时间一律用 UTC 秒存整数
--   * 表名与列名用英文；注释用中文
--   * 幂等写入靠 UNIQUE 约束，不靠应用层判重

PRAGMA foreign_keys = ON;

-- ============================================================
-- 版本与迁移
-- ============================================================
CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER PRIMARY KEY,
    applied_at  INTEGER NOT NULL
);

-- ============================================================
-- 用户与登录
-- ============================================================
CREATE TABLE IF NOT EXISTS users (
    user_id        TEXT PRIMARY KEY,              -- 稳定、随机、不随邮箱变化
    email          TEXT NOT NULL UNIQUE,          -- 小写归一化
    password_hash  TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active','pending_deletion','banned')),
    pw_version     INTEGER NOT NULL DEFAULT 1,    -- 改密即 +1，旧会话全失效
    trial_source   TEXT,                          -- 注册来源：活动码、渠道
    created_at     INTEGER NOT NULL,
    deleted_at     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

-- 登录态。滑动过期：有活动就顺延（方案第 2 章 D8）
CREATE TABLE IF NOT EXISTS user_sessions (
    sid          TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(user_id),
    user_agent   TEXT NOT NULL DEFAULT '',
    ip_digest    TEXT NOT NULL DEFAULT '',        -- 只存摘要，不存明文 IP
    created_at   INTEGER NOT NULL,
    last_seen    INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL,
    revoked_at   INTEGER,
    revoked_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON user_sessions(user_id, last_seen DESC);

-- 最近登录记录，含失败（方案 7.7 / PRD Q84）
CREATE TABLE IF NOT EXISTS login_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    email      TEXT NOT NULL,
    ok         INTEGER NOT NULL,                  -- 1 成功 / 0 失败
    reason     TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    ip_digest  TEXT NOT NULL DEFAULT '',
    at         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_email ON login_events(email, at DESC);

-- 邮箱验证 / 找回密码 的一次性令牌
CREATE TABLE IF NOT EXISTS email_tokens (
    token      TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(user_id),
    kind       TEXT NOT NULL CHECK (kind IN ('verify','reset','cancel_deletion')),
    expires_at INTEGER NOT NULL,
    used_at    INTEGER
);

-- ============================================================
-- 商品与订单
-- ============================================================
CREATE TABLE IF NOT EXISTS offers (
    offer_id     TEXT PRIMARY KEY,                -- 如 plus-3-30d
    tier         TEXT NOT NULL CHECK (tier IN ('plus','pro')),
    vehicle      INTEGER NOT NULL,                -- 1=独享 3=三人车 5=五人车
    days         INTEGER NOT NULL,
    price_minor  INTEGER NOT NULL,                -- 分
    listed       INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_offers_listed ON offers(listed, tier, vehicle, days);

CREATE TABLE IF NOT EXISTS orders (
    order_id       TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(user_id),
    offer_id       TEXT NOT NULL REFERENCES offers(offer_id),
    -- 这笔订单在干什么。三件事的价格算法不同，事后要能分开看：
    --   purchase 买一张新月票
    --   renewal  给已有月票续期（延长 ends_at）
    --   upgrade  补差价换车型/档位（amount_minor 是差价，不是全价）
    kind           TEXT NOT NULL DEFAULT 'purchase'
                   CHECK (kind IN ('purchase','renewal','upgrade')),
    -- 这笔订单动的是哪张月票。**必须有**：升级和续费都不新建月票，
    -- 只改 ends_at / vehicle；没有这一列就没法回答「这张月票为什么是现在这个到期时间」。
    -- 存进 audit_events 是不行的——那里只留 30 天，而月票要能永久逐笔解释。
    entitlement_id TEXT REFERENCES entitlements(entitlement_id),
    -- 下单时的快照：改价不影响已有订单
    tier           TEXT NOT NULL,
    vehicle        INTEGER NOT NULL,
    days           INTEGER NOT NULL,
    amount_minor   INTEGER NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','paid','closed','refunding','refunded','failed')),
    provider       TEXT NOT NULL DEFAULT '',      -- epay
    provider_txn   TEXT NOT NULL DEFAULT '',      -- 渠道流水号
    created_at     INTEGER NOT NULL,
    paid_at        INTEGER,                       -- 以渠道核实的时间为准
    closed_at      INTEGER,
    -- 席位占位：下单即占，避免并发超卖
    hold_account_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, created_at);
-- 幂等：同一渠道的同一笔流水只能落一次
CREATE UNIQUE INDEX IF NOT EXISTS uniq_orders_txn
    ON orders(provider, provider_txn) WHERE provider_txn <> '';

CREATE TABLE IF NOT EXISTS payment_receipts (
    order_id        TEXT PRIMARY KEY REFERENCES orders(order_id),
    provider        TEXT NOT NULL,
    provider_txn    TEXT NOT NULL,
    amount_minor    INTEGER NOT NULL,
    paid_at         INTEGER NOT NULL,
    raw_digest      TEXT NOT NULL DEFAULT '',     -- 回调体摘要，不存原文
    verified_at     INTEGER NOT NULL
);

-- ============================================================
-- 权益与席位
-- ============================================================
-- 一张「月票」。到期时间 = ends_at（已含续费与补时），
-- 但每次变化都在 compensations / orders 里留痕，可逐笔解释。
CREATE TABLE IF NOT EXISTS entitlements (
    entitlement_id  TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL REFERENCES users(user_id),
    tier            TEXT NOT NULL CHECK (tier IN ('plus','pro')),
    vehicle         INTEGER NOT NULL,
    source_order_id TEXT REFERENCES orders(order_id),
    starts_at       INTEGER NOT NULL,
    ends_at         INTEGER NOT NULL,
    retained_until  INTEGER NOT NULL DEFAULT 0,   -- 席位保留到（含 3 天）
    home_account_id TEXT,                         -- 本属号：原配号，换号后仍指它
    state           TEXT NOT NULL DEFAULT 'active'
                    CHECK (state IN ('pending','active','expired','revoked')),
    created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ent_user ON entitlements(user_id, ends_at DESC);
CREATE INDEX IF NOT EXISTS idx_ent_expiry ON entitlements(state, ends_at);

-- 席位：追加式。当前席位 = state='active' 的那一行。
-- 换号、换回、永久转移都新增一行，旧行不删（方案 2.4）
CREATE TABLE IF NOT EXISTS seats (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    entitlement_id TEXT NOT NULL REFERENCES entitlements(entitlement_id),
    account_id     TEXT NOT NULL,
    state          TEXT NOT NULL CHECK (state IN ('active','retained','released')),
    reason         TEXT NOT NULL,                 -- assign / swap / swap_back / promote / manual
    prev_seat_id   INTEGER REFERENCES seats(id),
    assigned_at    INTEGER NOT NULL,
    released_at    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_seats_ent ON seats(entitlement_id, state);
CREATE INDEX IF NOT EXISTS idx_seats_acct ON seats(account_id, state);

-- 补时：每次一行，永久保留
CREATE TABLE IF NOT EXISTS compensations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    entitlement_id TEXT NOT NULL REFERENCES entitlements(entitlement_id),
    seconds        INTEGER NOT NULL,
    reason         TEXT NOT NULL,                 -- fault / site_incident / upstream_outage / manual
    detail         TEXT NOT NULL DEFAULT '',
    actor          TEXT NOT NULL DEFAULT 'system',
    at             INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comp_ent ON compensations(entitlement_id, at DESC);

-- 试用挂载：不占付费人数（方案 4.2）
CREATE TABLE IF NOT EXISTS trial_mounts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT NOT NULL REFERENCES users(user_id),
    account_id TEXT NOT NULL,
    state      TEXT NOT NULL CHECK (state IN ('active','ended')),
    mounted_at INTEGER NOT NULL,
    ended_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_trial_acct ON trial_mounts(account_id, state);
CREATE INDEX IF NOT EXISTS idx_trial_user ON trial_mounts(user_id, state);

-- Free 挂载：不限人数
CREATE TABLE IF NOT EXISTS free_mounts (
    user_id    TEXT NOT NULL REFERENCES users(user_id),
    account_id TEXT NOT NULL,
    mounted_at INTEGER NOT NULL,
    PRIMARY KEY (user_id)
);

-- ============================================================
-- 体验次数：储值卡流水（方案 5.5）
-- ============================================================
CREATE TABLE IF NOT EXISTS credit_entries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT NOT NULL REFERENCES users(user_id),
    amount     INTEGER NOT NULL,                  -- 正=发放，负=消耗
    source     TEXT NOT NULL,                     -- signup / checkin / promo / referral / migrate / use
    expires_at INTEGER NOT NULL,                  -- 消耗行也带，便于按到期日先扣
    ref        TEXT NOT NULL DEFAULT '',          -- 来源对象：活动码、邀请关系
    at         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credit_user ON credit_entries(user_id, expires_at, id);
-- 幂等：同一来源的同一对象只发一次
CREATE UNIQUE INDEX IF NOT EXISTS uniq_credit_grant
    ON credit_entries(user_id, source, ref) WHERE amount > 0;

-- 消耗明细：一次成功的生成扣一次，turn_id 保证不重复扣
CREATE TABLE IF NOT EXISTS credit_uses (
    turn_id     TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(user_id),
    entry_id    INTEGER REFERENCES credit_entries(id),  -- 扣的那笔（可能跨笔，主笔在此）
    kind        TEXT NOT NULL,                    -- chat / research
    at          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credit_uses_user ON credit_uses(user_id, at DESC);

-- ============================================================
-- 上游号、出口、状态卡
-- ============================================================
CREATE TABLE IF NOT EXISTS egress (
    egress_id     TEXT PRIMARY KEY,
    url           TEXT NOT NULL UNIQUE,
    label         TEXT NOT NULL DEFAULT '',
    max_accounts  INTEGER NOT NULL DEFAULT 3,     -- 方案 4.7：一个出口最多 3 个号
    state         TEXT NOT NULL DEFAULT 'healthy'
                  CHECK (state IN ('healthy','degraded','down')),
    last_migrated_at INTEGER
);

CREATE TABLE IF NOT EXISTS accounts (
    account_id   TEXT PRIMARY KEY,
    -- 四档：Free / Plus / Pro Lite / Pro。
    -- **Pro Lite 是上游真实存在的第四档**，不是我们的第五档——老库导入时确实遇到过一个
    -- （`RELEASE_PLAN.md` 记过：导入资格检测漏了它，把合法的 Pro Lite 号误报成
    -- 「订阅未核实」）。这里如实记下来，**不折算成 Pro**：折算会让「这个号到底能提供
    -- 什么」变成一句猜的话，而我们卖的是承诺。
    plan_type    TEXT NOT NULL
                 CHECK (plan_type IN ('plus','pro','prolite','free')),
    status       TEXT NOT NULL DEFAULT 'probing'
                 CHECK (status IN ('probing','normal','busy','fault','disabled')),
    egress_id    TEXT REFERENCES egress(egress_id),
    fingerprint  TEXT NOT NULL DEFAULT '{}',      -- JSON：完整的设备画像
    note         TEXT NOT NULL DEFAULT '',
    created_at   INTEGER NOT NULL,
    disabled_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_accounts_plan ON accounts(plan_type, status);
CREATE INDEX IF NOT EXISTS idx_accounts_egress ON accounts(egress_id);

-- 凭据：轮换即新增一行，旧行保留（方案 2.4「凭据只是访问材料」）
CREATE TABLE IF NOT EXISTS account_credentials (
    account_id  TEXT NOT NULL REFERENCES accounts(account_id),
    version     INTEGER NOT NULL,
    kind        TEXT NOT NULL,                    -- sess / at / rt
    secret      TEXT NOT NULL,                    -- 加密或明文取决于部署；不进日志
    created_at  INTEGER NOT NULL,
    retired_at  INTEGER,
    PRIMARY KEY (account_id, version)
);

-- 状态卡：账号健康的唯一数据源（方案 1.4）
CREATE TABLE IF NOT EXISTS state_cards (
    account_id     TEXT PRIMARY KEY REFERENCES accounts(account_id),
    status         TEXT NOT NULL CHECK (status IN ('normal','busy','fault')),
    reason         TEXT NOT NULL DEFAULT '',
    cooldown_until INTEGER NOT NULL DEFAULT 0,    -- 冷却到此刻之前不放行
    since          INTEGER NOT NULL,              -- 进入当前状态的时间（用于升级时限）
    downgrade_at   INTEGER NOT NULL DEFAULT 0,    -- 繁忙升级为故障的时限
    updated_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cards_status ON state_cards(status, cooldown_until);

-- 健康与故障证据：只记事件，状态由状态卡唯一承载
CREATE TABLE IF NOT EXISTS health_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    kind       TEXT NOT NULL,                     -- credential / identity / subscription / rate_limit / challenge / upstream / probe
    verdict    TEXT NOT NULL,                     -- ok / fail / unknown
    detail     TEXT NOT NULL DEFAULT '',
    at         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_health_acct ON health_events(account_id, at DESC);

-- 换号台账：一次换号一行，换回时回填
CREATE TABLE IF NOT EXISTS swap_records (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    entitlement_id TEXT REFERENCES entitlements(entitlement_id),
    user_id        TEXT NOT NULL REFERENCES users(user_id),
    from_account_id TEXT NOT NULL,
    to_account_id   TEXT NOT NULL,
    reason         TEXT NOT NULL,
    swapped_at     INTEGER NOT NULL,
    swapped_back_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_swap_user ON swap_records(user_id, swapped_at DESC);
CREATE INDEX IF NOT EXISTS idx_swap_from ON swap_records(from_account_id, swapped_back_at);

-- ============================================================
-- 对话台账：只存归属与元信息，不存正文（方案 3.5 / PRD Q51）
-- ============================================================
CREATE TABLE IF NOT EXISTS conversations (
    conv_id     TEXT PRIMARY KEY,                 -- 上游对话编号
    owner_id    TEXT NOT NULL,                    -- 归属键：user_id 或挂载身份的摘要
    account_id  TEXT NOT NULL,                    -- 正文在哪个号上
    title       TEXT NOT NULL DEFAULT '',
    mode        TEXT NOT NULL DEFAULT 'writable'
                CHECK (mode IN ('writable','readonly','unavailable')),
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_owner ON conversations(owner_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_conv_account ON conversations(account_id);

-- ============================================================
-- 福利：活动码、签到、邀请（方案 5.5–5.6）
-- ============================================================
CREATE TABLE IF NOT EXISTS promo_codes (
    code        TEXT PRIMARY KEY,
    channel     TEXT NOT NULL,                    -- 渠道标记
    credit_amount INTEGER NOT NULL,
    valid_days  INTEGER NOT NULL DEFAULT 30,
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS promo_redemptions (
    code      TEXT NOT NULL REFERENCES promo_codes(code),
    user_id   TEXT NOT NULL REFERENCES users(user_id),
    at        INTEGER NOT NULL,
    PRIMARY KEY (code, user_id)                   -- 一码一人一次
);

-- 签到：14 天窗口内累计 7 次（方案 5.5）
CREATE TABLE IF NOT EXISTS checkins (
    user_id  TEXT NOT NULL REFERENCES users(user_id),
    day      TEXT NOT NULL,                       -- 北京时间的日期
    at       INTEGER NOT NULL,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS checkin_windows (
    user_id      TEXT PRIMARY KEY REFERENCES users(user_id),
    started_at   INTEGER NOT NULL,
    ends_at      INTEGER NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS referrals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    inviter_id   TEXT NOT NULL REFERENCES users(user_id),
    invitee_id   TEXT NOT NULL REFERENCES users(user_id),
    state        TEXT NOT NULL DEFAULT 'pending'
                 CHECK (state IN ('pending','activated','paid','rewarded','rejected')),
    created_at   INTEGER NOT NULL,
    activated_at INTEGER,
    paid_at      INTEGER,
    UNIQUE (invitee_id)                           -- 一个被邀请人只归一个邀请人
);
CREATE INDEX IF NOT EXISTS idx_ref_inviter ON referrals(inviter_id, state);

-- 防作弊信号：同设备/同支付账号（方案 5.6）
CREATE TABLE IF NOT EXISTS referral_signals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    invitee_id TEXT NOT NULL,
    kind       TEXT NOT NULL,                     -- device / payment_account / ip
    value_digest TEXT NOT NULL,                   -- 摘要，不存原文
    at         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refsig ON referral_signals(kind, value_digest);

-- ============================================================
-- 上传代发：不透明句柄（方案 3.6）
-- ============================================================
-- 上游返回的上传地址是**带签名的可写地址**，等于一把能往这个号里塞东西的钥匙。
-- 直接交给用户，他就能绕过我们往这个共享账号里写任意内容。所以：
--   用户拿到的是 handle，真地址只存在这里，由服务端代发。
-- 句柄必须归人所有——否则 B 能用 A 的句柄取到 A 的文件（同一个号，上游只认账号）。
--
-- upload_url 是短期签名，属于凭据类内容：不进日志，不对外暴露，过期即无用。
CREATE TABLE IF NOT EXISTS file_handles (
    handle      TEXT PRIMARY KEY,
    owner_id    TEXT NOT NULL,
    account_id  TEXT NOT NULL,
    upstream_id TEXT NOT NULL DEFAULT '',         -- 上游文件编号
    upload_url  TEXT NOT NULL DEFAULT '',         -- 短期签名地址，凭据类，不进日志
    name        TEXT NOT NULL DEFAULT '',
    state       TEXT NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending','uploaded','delivered','expired')),
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_owner ON file_handles(owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_file_expiry ON file_handles(expires_at);
-- 同一个文件对同一个人只登记一次。生成响应会因为重试、断线重连被看两遍，
-- 不去重的话归属校验表会随重试无限长。
CREATE UNIQUE INDEX IF NOT EXISTS uniq_file_upstream
    ON file_handles(owner_id, upstream_id) WHERE upstream_id <> '';

-- ============================================================
-- 进入聊天域的一次性票据（方案 6.3）
-- ============================================================
-- 老系统要经过四跳（enter → start → authorize → consume），中位数 1.5–2 秒，
-- 其中 95% 以上是网络往返，而且跨了两台机器。新系统把四跳压成一跳：
-- 主站生成票据后直接 302 指向聊天域的最终地址。
--
-- **票据本身不能省。** 它的作用是「主站和聊天域之间建立登录态」，
-- 而且**把席位绑定在服务端**——没有它，聊天域就只能相信客户端报上来的
-- 账号编号，那等于用户可以自己挑要坐谁的号。
--
-- 一次性靠 `used_at` 的原子写入（`UPDATE ... WHERE used_at IS NULL` 的 rowcount），
-- 不靠「先查再写」——并发下先查再写会漏。
CREATE TABLE IF NOT EXISTS entry_tickets (
    ticket     TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(user_id),
    account_id TEXT NOT NULL,
    exclusive  INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ticket_expiry ON entry_tickets(expires_at);

-- ============================================================
-- 深度研究的消费台账
-- ============================================================
-- 上游只报「这个号还剩几次」，**不报「这个席位用掉几次」**。而额度是按席位切分的，
-- 所以「本席位还剩多少」= 份额 − 本席位已用。少了这张表，算出来的是**上限**，
-- 自己已经用掉的那几次没被减掉——表现是「界面说还有 5 次，用了一次就没了」。
--
-- 周期起点从上游读数反推（`resets_at − 30 天`），所以这里只记时刻，
-- 不记周期编号——周期编号会随上游口径变化，记下来就成了第二个事实来源。
CREATE TABLE IF NOT EXISTS quota_uses (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    entitlement_id TEXT NOT NULL REFERENCES entitlements(entitlement_id),
    turn_id        TEXT NOT NULL UNIQUE,        -- 同一次生成不重复计
    at             INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quota_uses ON quota_uses(entitlement_id, at);

-- ============================================================
-- WebSocket 中继的服务端引用
-- ============================================================
-- 有一种回复只通过长连接送达（实测 2026-09-14：上游交接出去那一轮走的是
-- `celsius/ws/user` 响应里宣告的 socket，而前端是直连上游主机的——用户连不上上游，
-- 所以 socket 必须在我们这里终止）。
--
-- 前端拿到的是**改写过的地址**：指向本站、带一个服务端签发的不透明引用。
-- 上游地址（含 verify token，属于凭据）只存在服务端，绝不进浏览器能看到的字节。
--
-- `ref_digest` / `sid_digest` 存摘要不存原文：库被读走一份，里面的引用也不能直接
-- 拿去用。引用绑定登录态，随登录态过期。
CREATE TABLE IF NOT EXISTS socket_refs (
    ref_digest   TEXT PRIMARY KEY,
    owner_id     TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    sid_digest   TEXT NOT NULL,
    origin       TEXT NOT NULL,
    upstream_url TEXT NOT NULL,                 -- 凭据类，不进日志
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_socket_ref_expiry ON socket_refs(expires_at);
CREATE INDEX IF NOT EXISTS idx_socket_ref_sid ON socket_refs(sid_digest);

-- ============================================================
-- 公告与审计
-- ============================================================
CREATE TABLE IF NOT EXISTS announcements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT NOT NULL,
    body       TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'info',      -- info / maintenance / fault
    published_at INTEGER NOT NULL,
    retracted_at INTEGER
);

CREATE TABLE IF NOT EXISTS announcement_reads (
    announcement_id INTEGER NOT NULL REFERENCES announcements(id),
    user_id         TEXT NOT NULL REFERENCES users(user_id),
    at              INTEGER NOT NULL,
    PRIMARY KEY (announcement_id, user_id)
);

-- 审计留痕：谁、何时、改了什么的什么、改前改后。保留 30 天（方案 8.2）
CREATE TABLE IF NOT EXISTS audit_events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      INTEGER NOT NULL,
    actor   TEXT NOT NULL,
    action  TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    before  TEXT NOT NULL DEFAULT '',
    after   TEXT NOT NULL DEFAULT '',
    ok      INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_events(at);

-- 管理员的待办与推送队列（方案 8.6：推送本期不做，但队列先有）
CREATE TABLE IF NOT EXISTS ops_queue (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,                     -- credential / identity / no_capacity / challenge / late_payment / release_cleanup / push
    subject    TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    state      TEXT NOT NULL DEFAULT 'open'
               CHECK (state IN ('open','done','dismissed','pending_push')),
    created_at INTEGER NOT NULL,
    closed_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_opsq ON ops_queue(state, kind, created_at);
