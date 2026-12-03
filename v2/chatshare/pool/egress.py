"""出口（车库）：一个出口最多停 3 个号（方案 4.7 / PRD Q71）。

两条硬规则，都是旧系统踩过的坑（方案 4.5）：

* **只有出口本身坏了才迁移。** 429 是号被限流，不是出口坏了；换出口会让号在 IP
  之间跳，那正是风控要找的信号。
* **每个号每天最多迁一次。** 节流的唯一来源是 ``health_events(kind='egress')`` 里记下
  的迁移事件——``egress.last_migrated_at`` 是出口级的字段，装不下「每个号每天一次」，
  那个字段按运维观察的需要维护（记最近一次涉及该出口的迁移）。

本模块直接读写 ``accounts`` 表：迁移是出口的事，绑定的写入口也在这里；
不 import accounts，避免池内循环依赖。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from chatshare import clock, config, ids
from chatshare.db import Db
from chatshare.errors import Conflict, NotFound

STATE_HEALTHY = "healthy"
STATE_DEGRADED = "degraded"
STATE_DOWN = "down"
STATES = (STATE_HEALTHY, STATE_DEGRADED, STATE_DOWN)

# 迁移事件写在健康证据里。审计与节流共用这一份流水，不另建一张表。
MIGRATION_KIND = "egress"


@dataclass(frozen=True)
class Egress:
    egress_id: str
    url: str
    label: str
    max_accounts: int
    state: str
    last_migrated_at: int | None


def _egress(row: sqlite3.Row) -> Egress:
    return Egress(
        egress_id=row["egress_id"],
        url=row["url"],
        label=row["label"],
        max_accounts=row["max_accounts"],
        state=row["state"],
        last_migrated_at=row["last_migrated_at"],
    )


# ---------------------------------------------------------------- 登记与查询


async def ensure(db: Db, url: str, *, label: str = "", max_accounts: int | None = None) -> str:
    """登记一个出口。同一个 url 只登记一次，返回它的编号。"""
    limit = config.settings.max_accounts_per_egress if max_accounts is None else max_accounts
    egress_id = ids.egress_id()

    def job(conn: sqlite3.Connection) -> str:
        conn.execute(
            "INSERT OR IGNORE INTO egress(egress_id, url, label, max_accounts) VALUES (?,?,?,?)",
            (egress_id, url, label, limit),
        )
        return conn.execute("SELECT egress_id FROM egress WHERE url=?", (url,)).fetchone()[0]

    return await db.run_write(job)


async def get(db: Db, egress_id: str) -> Egress:
    def job(conn: sqlite3.Connection) -> Egress:
        return _egress(_row(conn, egress_id))

    return await db.run_read(job)


async def list_all(db: Db) -> list[Egress]:
    def job(conn: sqlite3.Connection) -> list[Egress]:
        rows = conn.execute("SELECT * FROM egress ORDER BY egress_id").fetchall()
        return [_egress(r) for r in rows]

    return await db.run_read(job)


async def set_state(db: Db, egress_id: str, state: str) -> None:
    """标记出口健康度。down 的出口不再接收新号。"""
    if state not in STATES:
        raise ValueError(f"未知出口状态: {state}")

    def job(conn: sqlite3.Connection) -> None:
        _row(conn, egress_id)
        conn.execute("UPDATE egress SET state=? WHERE egress_id=?", (state, egress_id))

    await db.run_write(job)


def mark_degraded(conn: sqlite3.Connection, egress_id: str) -> None:
    """同步版：把出口标成 degraded。给「按证据升级」那条路用（`egress_health`）。

    `down` 不降级成 `degraded`：彻底不通是一个更重的结论，不该被一次挑战抬轻。
    自己的写入口只有这一组函数——闸口那边只记证据（`health_events`），
    SQL 不散到第二个文件去。
    """
    conn.execute("UPDATE egress SET state=? WHERE egress_id=? AND state=?",
                 (STATE_DEGRADED, egress_id, STATE_HEALTHY))


async def accounts_on(db: Db, egress_id: str) -> list[str]:
    """这个出口上绑着哪些号（含已下线的：下线不释放绑定）。"""

    def job(conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            "SELECT account_id FROM accounts WHERE egress_id=? ORDER BY created_at DESC, account_id",
            (egress_id,),
        ).fetchall()
        return [r[0] for r in rows]

    return await db.run_read(job)


async def load(db: Db, egress_id: str) -> int:
    """这个出口停了几个号。"""

    def job(conn: sqlite3.Connection) -> int:
        return account_count(conn, egress_id)

    return await db.run_read(job)


# ---------------------------------------------------------------- 迁移


async def migrate(db: Db, account_id: str, *, to_egress_id: str, reason: str,
                  at: int | None = None) -> None:
    """把一个号迁到另一个出口。每个号每天最多一次，这里挡。

    调用方只能在「出口本身坏了」时调它（PRD 判定表：出口不通 → 迁移）。
    429、挑战、上游 5xx 都不是迁移的理由——那是号的问题，不是出口的问题。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT egress_id FROM accounts WHERE account_id=?", (account_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"账号不存在: {account_id}")
        from_egress_id = row["egress_id"]
        if from_egress_id == to_egress_id:
            raise Conflict(f"账号已经在这个出口上: {account_id} -> {to_egress_id}")
        _require_not_migrated_today(conn, account_id, now)
        require_room(conn, to_egress_id)
        _bind(conn, account_id, to_egress_id, now, reason, from_egress_id)

    await db.run_write(job)


async def migrate_off(db: Db, egress_id: str, *, reason: str, at: int | None = None) -> list[str]:
    """出口坏了：把它上面的号挪到健康出口。

    迁不动的（今天已经迁过、或全池没有空位）留在原地并如实返回，由运维处理。
    出口本身被标成 down——这是这次迁移的前提事实，一起写下去。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> list[str]:
        _row(conn, egress_id)
        conn.execute("UPDATE egress SET state=? WHERE egress_id=?", (STATE_DOWN, egress_id))
        account_ids = [r[0] for r in conn.execute(
            "SELECT account_id FROM accounts WHERE egress_id=? AND status <> 'disabled'"
            " ORDER BY created_at DESC, account_id",
            (egress_id,),
        ).fetchall()]
        moved: list[str] = []
        for account_id in account_ids:
            target = _pick_room(conn, now, exclude=(egress_id,))
            if target is None:
                break
            if _migrated_today(conn, account_id, now):
                continue
            _bind(conn, account_id, target, now, reason, egress_id)
            moved.append(account_id)
        return moved

    return await db.run_write(job)


async def rebalance(db: Db, *, at: int | None = None) -> list[str]:
    """把号从拥挤出口挪到空闲出口。

    线上现在是一个出口 30 个号，规则是 3 个（方案 4.7）。每迁一次就是一次 IP 变化，
    所以这里一次只做该做的：每个号每天最多迁一次（由 migrate 的节流挡住），
    剩下的分批、分天迁完。迁得动的迁走——优先迁最新绑上去的号，
    它们在旧 IP 上的历史最短。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> list[str]:
        crowded = [r for r in conn.execute(
            "SELECT egress_id, max_accounts FROM egress ORDER BY egress_id"
        ).fetchall()]
        moved: list[str] = []
        for row in crowded:
            egress_id, limit = row["egress_id"], row["max_accounts"]
            excess = account_count(conn, egress_id) - limit
            if excess <= 0:
                continue
            account_ids = [r[0] for r in conn.execute(
                "SELECT account_id FROM accounts WHERE egress_id=? AND status <> 'disabled'"
                " ORDER BY created_at DESC, account_id",
                (egress_id,),
            ).fetchall()]
            for account_id in account_ids:
                if excess <= 0:
                    break
                if _migrated_today(conn, account_id, now):
                    continue
                target = _pick_room(conn, now, exclude=(egress_id,))
                if target is None:
                    break
                _bind(conn, account_id, target, now, "出口超容，重排", egress_id)
                moved.append(account_id)
                excess -= 1
        return moved

    return await db.run_write(job)


# ---------------------------------------------------------------- 同事务小工具


def require_room(conn: sqlite3.Connection, egress_id: str) -> None:
    """这个出口还能不能再停一个号。新号从门口就挡住，不等到重排。

    顺带要求出口是健康的：往坏出口上放号等于一放上去就要迁。
    """
    row = _row(conn, egress_id)
    if row["state"] != STATE_HEALTHY:
        raise Conflict(f"出口不是健康状态: {egress_id} ({row['state']})")
    used = account_count(conn, egress_id)
    if used >= row["max_accounts"]:
        raise Conflict(f"出口已满: {egress_id} ({used}/{row['max_accounts']})")


def account_count(conn: sqlite3.Connection, egress_id: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE egress_id=?", (egress_id,)
    ).fetchone()[0]


def _row(conn: sqlite3.Connection, egress_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM egress WHERE egress_id=?", (egress_id,)).fetchone()
    if row is None:
        raise NotFound(f"出口不存在: {egress_id}")
    return row


def _bind(conn: sqlite3.Connection, account_id: str, to_egress_id: str, now: int,
          reason: str, from_egress_id: str | None) -> None:
    """改绑定并留痕。绑定的写入口只有这一个。"""
    conn.execute(
        "UPDATE accounts SET egress_id=? WHERE account_id=?", (to_egress_id, account_id)
    )
    conn.execute(
        "INSERT INTO health_events(account_id, kind, verdict, detail, at) VALUES (?,?,?,?,?)",
        (account_id, MIGRATION_KIND, "ok",
         f"迁移出口 {from_egress_id or '-'} -> {to_egress_id}：{reason}"[:200], now),
    )
    conn.execute(
        "UPDATE egress SET last_migrated_at=? WHERE egress_id IN (?,?)",
        (now, to_egress_id, from_egress_id or to_egress_id),
    )


def _migrated_today(conn: sqlite3.Connection, account_id: str, now: int) -> bool:
    row = conn.execute(
        "SELECT MAX(at) FROM health_events WHERE account_id=? AND kind=?",
        (account_id, MIGRATION_KIND),
    ).fetchone()
    return row[0] is not None and row[0] > now - clock.DAY


def _require_not_migrated_today(conn: sqlite3.Connection, account_id: str, now: int) -> None:
    if _migrated_today(conn, account_id, now):
        raise Conflict(f"这个号今天已经迁过出口: {account_id}")


def _pick_room(conn: sqlite3.Connection, now: int, *, exclude: tuple[str, ...]) -> str | None:
    """挑一个有空位的健康出口，优先最空的（把绑定摊开，别都堆在同一个 IP 上）。"""
    rows = conn.execute(
        """SELECT e.egress_id, e.max_accounts,
                  (SELECT COUNT(*) FROM accounts a WHERE a.egress_id = e.egress_id) AS used
           FROM egress e
           WHERE e.state = ? AND e.egress_id NOT IN ({})
           ORDER BY used ASC, e.egress_id""".format(
            ",".join("?" * len(exclude))),
        (STATE_HEALTHY, *exclude),
    ).fetchall()
    for row in rows:
        if row["used"] < row["max_accounts"]:
            return row["egress_id"]
    return None
