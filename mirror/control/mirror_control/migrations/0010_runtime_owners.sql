-- 运行态归属护栏（P0.3）。
--
-- 一个账号同一时间只能有一个镜像写它的运行态：轮换 session-token、刷新
-- cookie、写 checkpoint，都是"最后写的人赢"。两个镜像同时持有同一个号，
-- 两边会各自轮换出一份 token，随后互相把对方踢下线——HEALTH_PROBE_DIAGNOSIS
-- 里的 split-brain 就是这个。
--
-- 所以这里记一行"这个号现在归谁"。镜像在建立连接前先认领（claim），
-- 非 owner 拿不到凭据、也探不了。归属带**硬到期**（lease_until）：实例崩溃
-- 时不要求它显式释放，TTL 到期后这里就视作空闲，另一个实例可以直接接管。
-- 这正是"进程被 kill -9 之后账号能自己回来"的那条路。
--
-- `state` 先只放 'owned'，但保留这一列：以后要区分"正在交接/冻结"这类
-- 状态时不用再改表。`IF NOT EXISTS` 让这份迁移可以在已经手工建过表的
-- 环境上重复执行。
CREATE TABLE IF NOT EXISTS runtime_owners (
  account_id   TEXT PRIMARY KEY,
  instance_id  TEXT NOT NULL,
  lease_until  INTEGER NOT NULL,
  heartbeat_at INTEGER NOT NULL,
  state        TEXT NOT NULL DEFAULT 'owned'
);

-- 过期清理和"这个号现在有没有主"是最热的两条查询。
CREATE INDEX IF NOT EXISTS runtime_owners_expiry
  ON runtime_owners(lease_until);
