"""分车（方案 4.2 / PRD 08 Q58、Q68）。

类比：付费乘客买的是固定座位，车坐满了就不再卖票；试用乘客搭顺风车，只能上还有
空位的车，每辆车最多带 10 个搭车的；Free 乘客坐公益大巴，不限人数。

只挑「正常」的号：生命周期通过完整检查（accounts.status），且状态卡是三态里的正常。
两件事各有各的家，这里只是同时读，不重算健康。

容量不足抛 ``errors.NoCapacity``，不返回假成功：售罄要在下单前就挡住。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from chatshare import clock, config
from chatshare.db import Db
from chatshare.errors import NoCapacity, NotFound
from chatshare.pool.accounts import PLAN_FREE, PLAN_PLUS

# 试用只占用 Plus 容量（PRD Q57：注册送 10 次成功的 Plus 使用；Q58 的拥挤问题
# 说的也是 Plus 号）。试用在哪个档位上跑不是一个可选项，所以不设参数。
TRIAL_PLAN = PLAN_PLUS

# 一个号上正在生效的付费席位。
_ACTIVE_SEATS = ("(SELECT COUNT(*) FROM seats s WHERE s.account_id = a.account_id"
                 " AND s.state = 'active')")
# 已经卖出去的席位：在座的 + 换号期间留给原用户的。
# 保留的席位算「已售出」——PRD Q70 说原号席位 7 天内不卖给别人，
# 分配时不算上它就会把别人的位子卖出去，人换回来时车已经满了。
_SOLD_SEATS = ("(SELECT COUNT(*) FROM seats s WHERE s.account_id = a.account_id"
               " AND s.state IN ('active','retained'))")
# 下单占位也算占座：orders 里「下单即占，避免并发超卖」（schema.sql 原话）。
# 这是对一条已声明的占位记录的计数，不是引用 commerce 模块。
_PENDING_HOLDS = ("(SELECT COUNT(*) FROM orders o WHERE o.hold_account_id = a.account_id"
                  " AND o.status = 'pending')")
# 活跃试用挂载。
_ACTIVE_TRIALS = ("(SELECT COUNT(*) FROM trial_mounts t WHERE t.account_id = a.account_id"
                  " AND t.state = 'active')")
# 车上付费席位的车型。同一个号上的席位车型一致，所以取 MAX 就是这辆车的车型。
_VEHICLE = ("COALESCE((SELECT MAX(e.vehicle) FROM seats s"
            " JOIN entitlements e ON e.entitlement_id = s.entitlement_id"
            " WHERE s.account_id = a.account_id AND s.state = 'active'), 1)")

# 还没清干净的号不许再分配（方案 8.3：分配器挑号前必须先过清理这一关）。
# 释放流程（pool.release 或 ops.release）都会在 ops_queue 记一行 release_cleanup，
# 关掉它才代表读回验证通过；只靠生命周期标记不够——健康检查会把通过检查的号
# 放回可分配，那样没清干净的号又会被分出去。
_CLEAN = ("NOT EXISTS (SELECT 1 FROM ops_queue q WHERE q.kind = 'release_cleanup'"
          " AND q.subject = a.account_id AND q.state = 'open')")

# 出口不健康就不往上放新号。**只挡新分配，不赶人**：已经坐下的用户换 IP 反而更像
# 风控要找的信号（见 `egress.migrate` 那两条硬规则）。出口的「健康」由主动探测维护
# （`pool/egress_health`）——在此之前它是个没人维护的字段，实测 18 个出口里 3 个
# 已经连不上而状态全是 healthy，新用户被放上去一开页面就是 403。
#
# 写成 NOT EXISTS 而不是 JOIN：`_OPEN` 有六处调用，加 JOIN 要六处同改，
# 漏一处就是「这个入口不看出口健康」这种查起来很痛的窟窿。
_EGRESS_OK = ("NOT EXISTS (SELECT 1 FROM egress g WHERE g.egress_id = a.egress_id"
              " AND g.state <> 'healthy')")

# 一个能接新用户的号：通过完整检查 + 状态卡正常 + 释放清理这一关过了 + 出口健康。
_OPEN = f"a.status = 'normal' AND c.status = 'normal' AND {_CLEAN} AND {_EGRESS_OK}"


@dataclass(frozen=True)
class Seat:
    id: int
    entitlement_id: str
    account_id: str
    state: str
    reason: str
    prev_seat_id: int | None
    assigned_at: int
    released_at: int | None


@dataclass(frozen=True)
class TrialMount:
    id: int
    user_id: str
    account_id: str
    state: str
    mounted_at: int
    ended_at: int | None


@dataclass(frozen=True)
class FreeMount:
    user_id: str
    account_id: str
    mounted_at: int


def _seat(row: sqlite3.Row) -> Seat:
    return Seat(
        id=row["id"],
        entitlement_id=row["entitlement_id"],
        account_id=row["account_id"],
        state=row["state"],
        reason=row["reason"],
        prev_seat_id=row["prev_seat_id"],
        assigned_at=row["assigned_at"],
        released_at=row["released_at"],
    )


# ---------------------------------------------------------------- 付费


async def find_paid_candidate(db: Db, *, tier: str, vehicle: int) -> str:
    """找一个能坐这趟车的号：先填同档同车型没坐满的车，没有就启用空号。

    下单时就要能挡住售罄，所以这个查询单独可用（下单占位与付款分配走同一条规则）。
    """

    def job(conn: sqlite3.Connection) -> str:
        return pick_paid(conn, tier=tier, vehicle=vehicle)

    return await db.run_read(job)


async def assign_seat(db: Db, entitlement_id: str, *, at: int | None = None) -> Seat:
    """给一份权益分配席位（付款即开通那一步调用）。

    同一个号上的所有付费乘客车型一致，所以「先填没坐满的同车型车」和
    「启用空号」两条规则合起来，等价于「同档、能装下这个车型的号」。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> Seat:
        row = conn.execute(
            "SELECT tier, vehicle, home_account_id FROM entitlements WHERE entitlement_id=?",
            (entitlement_id,),
        ).fetchone()
        if row is None:
            raise NotFound(f"权益不存在: {entitlement_id}")
        account_id = pick_paid(conn, tier=row["tier"], vehicle=row["vehicle"])
        cur = conn.execute(
            "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
            " VALUES (?,?, 'active', 'assign', ?)",
            (entitlement_id, account_id, now),
        )
        # 本属号：首次分配时记下，换号后仍指它（方案 2.4）。
        if row["home_account_id"] is None:
            conn.execute(
                "UPDATE entitlements SET home_account_id=? WHERE entitlement_id=?",
                (account_id, entitlement_id),
            )
        seat = conn.execute("SELECT * FROM seats WHERE id=?", (cur.lastrowid,)).fetchone()
        return _seat(seat)

    return await db.run_write(job)


def pick_paid(conn: sqlite3.Connection, *, tier: str, vehicle: int) -> str:
    """付费候选的唯一来源。找不到就抛 NoCapacity。"""
    partial = conn.execute(
        f"""SELECT a.account_id, {_SOLD_SEATS} + {_PENDING_HOLDS} AS used
            FROM accounts a JOIN state_cards c ON c.account_id = a.account_id
            WHERE {_OPEN} AND a.plan_type = ?
              AND EXISTS (SELECT 1 FROM seats s JOIN entitlements e ON e.entitlement_id = s.entitlement_id
                          WHERE s.account_id = a.account_id AND s.state = 'active' AND e.vehicle = ?)
              AND {_SOLD_SEATS} + {_PENDING_HOLDS} < ?
            ORDER BY used ASC, a.created_at, a.account_id
            LIMIT 1""",
        (tier, vehicle, vehicle),
    ).fetchone()
    if partial is not None:
        return partial["account_id"]

    # 空号：一个付费席位都没有的车。试用挂载不算占座，所以空号上可以有试用乘客。
    empty = conn.execute(
        f"""SELECT a.account_id, {_ACTIVE_TRIALS} AS trials
            FROM accounts a JOIN state_cards c ON c.account_id = a.account_id
            WHERE {_OPEN} AND a.plan_type = ?
              AND {_SOLD_SEATS} = 0
              AND {_PENDING_HOLDS} < ?
            ORDER BY trials ASC, a.created_at, a.account_id
            LIMIT 1""",
        (tier, vehicle),
    ).fetchone()
    if empty is None:
        raise NoCapacity(f"没有可分配的同档{vehicle}人车或空号: {tier}")
    return empty["account_id"]


# ---------------------------------------------------------------- 试用


def trial_accepts(conn: sqlite3.Connection, account_id: str) -> bool:
    """这个号还能不能接（或留住）一个试用乘客。

    只上空号或没卖满的拼车号；独享号（1 人车）和已经坐满的付费车不接。
    车必须是正常的——繁忙的车不再接新试用，已在车上的下次进入时换走。
    """
    row = conn.execute(
        f"""SELECT {_SOLD_SEATS} AS seats, {_VEHICLE} AS vehicle, {_ACTIVE_TRIALS} AS trials,
                   a.status AS lifecycle, c.status AS health, a.plan_type AS plan
            FROM accounts a JOIN state_cards c ON c.account_id = a.account_id
            WHERE a.account_id = ?""",
        (account_id,),
    ).fetchone()
    if row is None or row["lifecycle"] != "normal" or row["health"] != "normal":
        return False
    if row["plan"] != TRIAL_PLAN:
        return False
    if row["seats"] >= row["vehicle"]:
        return False
    return row["trials"] < config.settings.max_trials_per_account


async def mount_trial(db: Db, user_id: str, *, at: int | None = None) -> TrialMount:
    """确保这个试用用户坐在一辆合格的车上（用户进入聊天时调用）。

    已经在合格的车上就不动；车坐满了、变繁忙了、或者这个号不再收试用，
    就在这次进入时换到别的车（PRD Q58 / 方案 4.2）；一个都换不到就结束旧挂载并
    如实说没容量，让调用方引导用户先用 Free——不返回一个假的挂载。

    换不到与换得动分成两次写：结束旧挂载这件事要算数，不能在抛异常时被回滚掉。
    """
    now = clock.now() if at is None else at

    def plan(conn: sqlite3.Connection) -> tuple[TrialMount | None, list[int], str | None]:
        current = conn.execute(
            "SELECT * FROM trial_mounts WHERE user_id=? AND state='active'"
            " ORDER BY mounted_at DESC, id DESC",
            (user_id,),
        ).fetchall()
        for row in current:
            if trial_accepts(conn, row["account_id"]):
                return (TrialMount(row["id"], row["user_id"], row["account_id"],
                                   row["state"], row["mounted_at"], row["ended_at"]),
                        [], None)
        return None, [row["id"] for row in current], pick_trial(conn)

    keep, stale_ids, target = await db.run_read(plan)
    if keep is not None:
        return keep

    if target is None:
        # 都满了就引导去 Free（PRD 08 / 06 Q58）。原来那个号已经不合格，
        # 不能继续挂在上面当没看见。
        await _close_mounts(db, stale_ids, now)
        raise NoCapacity("没有可用的试用号，请先用 Free")

    def job(conn: sqlite3.Connection) -> TrialMount:
        for mount_id in stale_ids:
            close_trial_mount(conn, mount_id, now)
        cur = conn.execute(
            "INSERT INTO trial_mounts(user_id, account_id, state, mounted_at) VALUES (?,?, 'active', ?)",
            (user_id, target, now),
        )
        return TrialMount(cur.lastrowid, user_id, target, "active", now, None)

    return await db.run_write(job)


async def _close_mounts(db: Db, mount_ids: list[int], now: int) -> None:
    def job(conn: sqlite3.Connection) -> None:
        for mount_id in mount_ids:
            close_trial_mount(conn, mount_id, now)

    await db.run_write(job)


async def end_trial_mount(db: Db, user_id: str, *, at: int | None = None) -> None:
    """结束这个用户的试用挂载（换号、转付费、号被下线时调用）。"""
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE trial_mounts SET state='ended', ended_at=? WHERE user_id=? AND state='active'",
            (now, user_id),
        )

    await db.run_write(job)


def pick_trial(conn: sqlite3.Connection) -> str | None:
    """挑一辆能接试用的车：空号或没卖满的拼车号，车上搭车的还没到上限。

    空号优先（已售席位少的排前面）：试用流量落在还没卖出去的容量上，
    有付费乘客的车少受影响。一次只挑一个号，换号流程（swap）也用这个函数，
    规则只有一个家。
    """
    row = conn.execute(
        f"""SELECT a.account_id, {_ACTIVE_TRIALS} AS trials
            FROM accounts a JOIN state_cards c ON c.account_id = a.account_id
            WHERE {_OPEN} AND a.plan_type = ?
              AND {_SOLD_SEATS} < {_VEHICLE}
              AND {_ACTIVE_TRIALS} < ?
            ORDER BY {_SOLD_SEATS} ASC, trials ASC, a.created_at, a.account_id
            LIMIT 1""",
        (TRIAL_PLAN, config.settings.max_trials_per_account),
    ).fetchone()
    return None if row is None else row["account_id"]


def close_trial_mount(conn: sqlite3.Connection, mount_id: int, now: int) -> None:
    """结束一个试用挂载。"""
    conn.execute(
        "UPDATE trial_mounts SET state='ended', ended_at=? WHERE id=? AND state='active'",
        (now, mount_id),
    )


def free_accepts(conn: sqlite3.Connection, account_id: str) -> bool:
    """这个号还能不能留住一个 Free 乘客。

    和 :func:`trial_accepts` 是同一个道理，而且**必须有**：号会被判繁忙、会被下线，
    而挂载记录不会自己消失。读挂载的人（``mirror/entry.resolve_seat``）如果不顺手
    问一句「这辆车现在还收不收他」，用户就会被钉在一个已经不能用的号上——
    实测就是这样：试用用户卡在一辆繁忙的车上，每次进入都是「服务繁忙」，
    而换车逻辑早就写好了，只是没人走到它。
    """
    row = conn.execute(
        f"""SELECT 1 FROM accounts a JOIN state_cards c ON c.account_id = a.account_id
            WHERE a.account_id = ? AND {_OPEN} AND a.plan_type = ?""",
        (account_id, PLAN_FREE),
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------- Free


async def mount_free(db: Db, user_id: str, *, at: int | None = None) -> FreeMount:
    """Free 挂载：只挂在 Free 号上，不限人数。"""
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> FreeMount:
        row = conn.execute(
            f"""SELECT f.user_id, f.account_id, f.mounted_at
                FROM free_mounts f
                JOIN accounts a ON a.account_id = f.account_id
                JOIN state_cards c ON c.account_id = a.account_id
                WHERE f.user_id = ? AND {_OPEN} AND a.plan_type = ?""",
            (user_id, PLAN_FREE),
        ).fetchone()
        if row is not None:
            return FreeMount(row["user_id"], row["account_id"], row["mounted_at"])

        target = conn.execute(
            f"""SELECT a.account_id
                FROM accounts a JOIN state_cards c ON c.account_id = a.account_id
                WHERE {_OPEN} AND a.plan_type = ?
                ORDER BY (SELECT COUNT(*) FROM free_mounts f WHERE f.account_id = a.account_id) ASC,
                         a.created_at, a.account_id
                LIMIT 1""",
            (PLAN_FREE,),
        ).fetchone()
        if target is None:
            raise NoCapacity("没有可用的 Free 号")
        conn.execute(
            "INSERT INTO free_mounts(user_id, account_id, mounted_at) VALUES (?,?,?)"
            " ON CONFLICT(user_id) DO UPDATE SET account_id=excluded.account_id, mounted_at=excluded.mounted_at",
            (user_id, target["account_id"], now),
        )
        return FreeMount(user_id, target["account_id"], now)

    return await db.run_write(job)


# ---------------------------------------------------------------- 车况查询


async def seat_count(db: Db, account_id: str) -> int:
    """车上有几个付费乘客。"""

    def job(conn: sqlite3.Connection) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM seats WHERE account_id=? AND state='active'", (account_id,)
        ).fetchone()[0]

    return await db.run_read(job)


async def trial_count(db: Db, account_id: str) -> int:
    """车上有几个搭车的。"""

    def job(conn: sqlite3.Connection) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM trial_mounts WHERE account_id=? AND state='active'", (account_id,)
        ).fetchone()[0]

    return await db.run_read(job)


async def seat_of(db: Db, entitlement_id: str) -> Seat | None:
    """这份权益现在坐哪。没有当前席位返回 None。"""

    def job(conn: sqlite3.Connection) -> Seat | None:
        row = conn.execute(
            "SELECT * FROM seats WHERE entitlement_id=? AND state='active'"
            " ORDER BY id DESC LIMIT 1",
            (entitlement_id,),
        ).fetchone()
        return None if row is None else _seat(row)

    return await db.run_read(job)
