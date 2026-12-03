"""分配器的 SQLite 存储（账本合并 · M1）。

`allocator.Store` 是一个协议：分配器只要求「列出候选账号」「占一个位子」
「还一个位子」。本模块把那三件事落到控制面的库里。

## 为什么占用要分两处读

商业侧的租约仍写在 `pb_leases`（由 `commerce._choose_on` 写），公益侧写在
`pool_leases`（由本模块写）。这不是两套账：分配器看到的是两者之和，而每一处
仍然只有一个写者（I3）。把商业那半边也迁到 `pool_leases` 要改 `commerce`
的预备/授权流程，收益只是"表少一张"，代价落在一个正在卖钱的路径上——所以
这里先读两处，等切换完再收。

## 为什么到期要在这里算

公益席位有硬期限。释放由站点主动调用，但站点崩溃或网络断开时，那条释放请求
不会到达。如果"占用"只按 `released_at IS NULL` 计，一次崩溃就会永久吃掉一个
席位。所以空闲的定义是 `released_at IS NULL AND expires_at > now`。
"""
from __future__ import annotations

from collections.abc import Sequence

from . import capacity as seats
from . import clock, commerce, public_pool_policy, serviceability

#: 公益席位一次入场的时长。与 `carpool/public_benefit.py` 的租约一致。
PUBLIC_LEASE_SECONDS = 30 * 60

#: 本存储当前接受的站点。商业侧的 `occupy` 还没接过来（见模块文档）。
PUBLIC_SITE = "public"

#: 没有商业策略的活号，在公益侧按几人车算。
#:
#: 合并之后公益不再有自己的号池：它看到的是控制面里的**全部活号**。其中
#: 一部分有商业策略（可售），另一部分没有（Free 车队、或暂不上市的号）——
#: 后者照样能被公益借，只是商业永远买不到。所以容量必须在这里给出，而不能
#: 要求每个号都有一行 `commerce_policies`。
# PUBLIC_SEATS moved to capacity.PUBLIC_SEATS_UNASSIGNED


def public_occupied_on(conn, account_id: str, at: int | None = None) -> int:
    at = clock.now() if at is None else at
    return conn.execute(
        "SELECT COUNT(*) FROM pool_leases"
        " WHERE site=? AND account_id=? AND released_at IS NULL AND expires_at>?",
        (PUBLIC_SITE, account_id, at)).fetchone()[0]


def occupied_on(conn, account_id: str, at: int | None = None) -> int:
    """一个号的全站占用。

    **不要在这里再加一次公益租约**：`commerce.occupied_on` 已经把它算进去了
    （合并账本时加的那一行）。第一版两边各加一次，一次预订就吃掉两个位子——
    这个错误在测试里表现为"5 人车只借得出 2 个座位"。
    """
    at = clock.now() if at is None else at
    return commerce.occupied_on(conn, account_id, at)


#: 这些状态意味着"这个号现在不能给新的人用"。
#:
#: 必须与 `serviceability.eligible` 的黑名单逐项一致。两处名单漂开的后果是
#: 一侧拒绝、另一侧照发：`probe_failed` / `absent` / `stale_credential` 在
#: 控制面的新销售路径上已经被拦，但分配器的 `select()` 只看这里的 `healthy`，
#: 漏一个就会把这些号借给公益——用户点进去，镜像是打不开的。
_UNHEALTHY = ('session_dead', 'anonymous_credential', 'api_mismatch',
              'no_credential', 'stale_credential', 'probe_failed', 'absent')


def _unhealthy(state) -> bool:
    return state in _UNHEALTHY


class SqliteStore:
    """`allocator.Store` 的 SQLite 实现。

    `write()` 由调用方提供：控制面在 `db.run` 的写事务里构造本对象，测试则在
    自己的连接上构造。存储不自己开事务——分配器的一次 reserve 必须和它写的
    事件日志在同一个事务里，否则崩溃会留下"扣了位子却没有事件"的账。
    """

    def __init__(self, conn, *, now=clock.now, include_public: bool = False):
        self._conn = conn
        self._now = now
        # 公益视图要把没有商业策略的活号也算进来；商业视图不能——那些号
        # 商业根本买不到，算进去只会把"还能卖几个"报大。
        self._include_public = include_public

    def for_site(self, site: str) -> SqliteStore:
        """同一份账、按站点给出的候选集。分配器只认这个入口。"""
        return SqliteStore(self._conn, now=self._now,
                           include_public=(site == PUBLIC_SITE))

    def accounts(self) -> Sequence[seats.Candidate]:
        at = self._now()
        rows = self._conn.execute(
            "SELECT a.account_id, a.tier, p.pool_policy, h.state AS health"
            " FROM accounts a LEFT JOIN commerce_policies p USING(account_id)"
            " LEFT JOIN account_health h ON h.account_id = a.account_id"
            " WHERE a.status='active' AND a.purpose<>'off'"
            " ORDER BY a.account_id").fetchall()
        result = []
        assigned = public_pool_policy.sites_on(self._conn) if public_pool_policy.active_on(self._conn) else None
        site = 'public' if self._include_public else 'commercial'
        for account_id, tier, policy, health in rows:
            if assigned is not None and assigned.get(account_id) != site:
                continue
            if assigned is not None and self._include_public:
                if tier != 'plus':
                    continue
                if serviceability.get_on(self._conn, account_id, at=at) is None:
                    continue
                capacity = public_pool_policy.PUBLIC_CAPACITY
            elif policy is None:
                if not self._include_public:
                    continue
                capacity = seats.PUBLIC_SEATS_UNASSIGNED
            else:
                capacity = seats.capacity_of(policy)
            # 大类 = 档位 × 人数，**不是**档位 × 策略名。没有策略的活号和
            # `shared_5` 是同一辆 5 人车：按策略名分会把同一个水位扣两次，
            # 5 个号各空 1 席时公益只能借 3 个而不是 4 个。Plus 5 人车和
            # Pro 5 人车仍是两个大类，各自留一个水位。
            category = f"{tier}:{capacity}"
            result.append(seats.Candidate(
                account_id=account_id,
                capacity=capacity,
                occupied=occupied_on(self._conn, account_id, at),
                # 健康的号才配出去。合并前公益用的是本地 `serviceability`，
                # 它会把 session_dead 挡在外面；换到控制面之后如果不在这里
                # 做同样的判断，死号会被借走——用户点进去就是打不开。
                # 这里只判断"健康观测有没有说不"。凭据层面的可服务判断放在
                # `borrowable`/`reserve` 两个入口上——那是"要不要把它给出去"
                # 的问题，不是容量快照该背的。
                healthy=not _unhealthy(health),
                category=category))
        return result

    def occupy(self, *, account_id: str, site: str, request_id: str) -> str:
        """占一个公益席位，返回席位字符串。

        席位号用 `p-<request_id 摘要>`：它不是数据库自增主键（那张表没有），
        而是一个**稳定且可重算**的标识。重复调用同一个 `request_id` 会拿到
        同一个席位号，`UNIQUE(site, request_id)` 保证不会重复扣减（I7）。
        """
        if site != PUBLIC_SITE:
            raise ValueError(f"pool store does not write site={site!r} yet")
        seat = f"p-{request_id}"
        # 行主键必须和 `Allocator.Lease.lease_id` 一致（`site-request_id`）。
        # 第一版存的是裸 `request_id`，于是释放请求带着 `public-r1` 来，
        # UPDATE 一行都没匹配上，位子永远回不来。
        lease_id = f"{site}-{request_id}"
        at = self._now()
        self._conn.execute(
            "INSERT INTO pool_leases"
            " (site, lease_id, request_id, account_id, seat, created_at, expires_at)"
            " VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(site, request_id) DO NOTHING",
            (site, lease_id, request_id, account_id, seat, at,
             at + PUBLIC_LEASE_SECONDS))
        row = self._conn.execute(
            "SELECT account_id, seat FROM pool_leases WHERE site=? AND request_id=?",
            (site, request_id)).fetchone()
        if row is None:
            raise RuntimeError("pool lease vanished after insert")
        if row[0] != account_id:
            raise RuntimeError(
                f"request {request_id!r} already holds account {row[0]!r}, "
                f"not {account_id!r}")
        return row[1]

    def release(self, *, lease_id: str) -> bool:
        return bool(self._conn.execute(
            "UPDATE pool_leases SET released_at=?, release_reason='released'"
            " WHERE site=? AND lease_id=? AND released_at IS NULL",
            (self._now(), PUBLIC_SITE, lease_id)).rowcount)
