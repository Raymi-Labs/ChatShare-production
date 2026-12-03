-- 跨站席位账本（账本合并 · M1）。
--
-- 为什么另起一张表，而不是复用 `pb_leases`：
--
-- `pb_leases` 的主键是自增 owner 派生的 `pb-<owner_id>`，而 `owner_id` 在
-- 两个库里指向不同的人（见 `seat_ids.py` 的说明）。把公益的租约塞进
-- `pb_leases` 会让 `pb-12` 在一个表里代表两个用户——那正是 I2 的破口。
-- 这里用 `(site, lease_id)` 做主键，站点是字符串的一部分，撞号在结构上
-- 不可能发生，也就不需要一次有风险的席位号迁移。
--
-- 为什么只放公益的租约：
-- 商业侧此刻仍由 `commerce._choose_on` 在自己的事务里写 `pb_leases`。
-- 让两边同时写同一张表，在切换完成前会重复计数。所以这张表先只承载
-- `site='public'`，商业的占用由 `commerce.occupied_on` 读取；分配器看到的
-- 是两者之和，数字上是一个池，写入上仍是一条路径一个写者（I3）。
CREATE TABLE pool_leases (
  site        TEXT NOT NULL CHECK (site IN ('commercial', 'public')),
  lease_id    TEXT NOT NULL,
  request_id  TEXT NOT NULL,
  account_id  TEXT NOT NULL,
  seat        TEXT NOT NULL,
  created_at  INTEGER NOT NULL,
  -- 硬到期。公益席位是一次入场 30 分钟的产品语义；释放由站点主动调用，
  -- 但站点崩溃/网络断掉时不能靠它把容量还回来。到期即失效是兜底。
  expires_at  INTEGER NOT NULL,
  released_at INTEGER,
  release_reason TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (site, lease_id),
  UNIQUE (site, request_id)
);

-- "这个号现在有几个占用" 是分配器最热的查询。
CREATE INDEX pool_leases_account ON pool_leases(account_id, released_at);
