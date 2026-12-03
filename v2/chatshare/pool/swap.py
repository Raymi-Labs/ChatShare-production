"""换号与换回（方案 4.6，PRD 08 Q70、Q75、Q76）。

类比：你的车送修，4S 店先借你一辆代步车。你的车修好并试驾一天没问题，下次你来时
换回；一周还没修好，代步车就正式给你。

本模块负责四件事：

* 号判故障后，自动把上面的付费用户与试用用户换到同档健康号（不等管理员确认）
* 原号上的席位保留 7 天，期间不卖给别人
* 补时：从用户第一次无法使用算到能用上新号，按小时向上取整，自动加到到期时间
* 原号连续正常 24 小时后，用户下次进入时换回

补时是唯一需要商业模块配合的地方：默认实现只做「加时间 + 留痕」，
``commerce.compensate`` 就绪后由调用方通过 ``compensate`` 参数注入接管，
这里不复制一份商业逻辑。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Callable

from chatshare import clock
from chatshare.db import Db
from chatshare.errors import NoCapacity, NotFound
from chatshare.pool import accounts, allocate, health

# 原号席位保留多久（PRD Q70：保留 7 天，期间不卖给别人）。
# 注意这不是 config.settings.retention_days —— 那是「到期后续费的保留期」，
# 是另一件事（PRD 04-purchase）。
SEAT_RETENTION_SECONDS = 7 * clock.DAY

# 原号连续正常多久才算恢复（PRD Q70）。
RECOVERY_SECONDS = 24 * 3600

# 故障原因 → 补时原因。compensations.reason 是分类，不是自由文本。
_MANUAL_COMPENSATION = "manual"
_FAULT_COMPENSATION = "fault"

# 同一个号上的席位车型一致；换不到同车型时按这个顺序退让（大车先试，更可能有空位）。
_VEHICLE_LADDER = (5, 3, 1)

# 注入点：商业账本的补时。函数在调用方的事务里同步执行。
# 生产接线：chatshare.ops.admin.commerce_compensate（见 tests 里的注入用例）。
CompensateFn = Callable[..., int]


@dataclass(frozen=True)
class Swap:
    """一个用户的换号结果。``to_account_id`` 为 None 表示暂时没车。"""

    user_id: str
    entitlement_id: str | None
    from_account_id: str
    to_account_id: str | None
    reason: str
    compensated_seconds: int


# ---------------------------------------------------------------- 补时


def compensate_entitlement(conn: sqlite3.Connection, entitlement_id: str, seconds: int,
                           *, reason: str, detail: str, at: int) -> int:
    """补时：写一行 compensations，并把权益到期时间往后推。

    生产接线传的是 ``chatshare.ops.admin.commerce_compensate``（它把这里接进商业账本，
    账本那边关键字叫 ``now``、返回的是补时行 id，由那一层对齐一次）。池子不能自己
    import commerce：分层规则只允许 pool → upstream，所以补时走注入。
    这个默认实现只做「加时 + 留痕」；商业账本那份还会顺带更新保留期。
    """
    if seconds <= 0:
        raise ValueError("补时秒数必须为正")
    conn.execute(
        "INSERT INTO compensations(entitlement_id, seconds, reason, detail, actor, at)"
        " VALUES (?,?,?,?, 'system', ?)",
        (entitlement_id, seconds, reason, detail[:200], at),
    )
    conn.execute(
        "UPDATE entitlements SET ends_at = ends_at + ? WHERE entitlement_id=?",
        (seconds, entitlement_id),
    )
    return seconds


def _compensation_reason(fault_reason: str) -> str:
    """人工下线算本站的问题，记 manual；其余算号的问题，记 fault。

    官方全局故障时我们根本不换号（见 handle_faults），所以这里不会出现
    upstream_outage 这一档。
    """
    return _MANUAL_COMPENSATION if fault_reason.startswith(health.MANUAL_PREFIX) else _FAULT_COMPENSATION


def ceil_hours(seconds: int) -> int:
    """按小时向上取整。"""
    return -(-int(seconds) // 3600)


# ---------------------------------------------------------------- 换号


async def handle_faults(db: Db, *, at: int | None = None, outage: bool | None = None,
                        compensate: CompensateFn = compensate_entitlement) -> list[Swap]:
    """把还在故障号上的用户换走。后台任务每轮调用一次即可。

    判据是「状态卡是故障，且上面还有活跃席位或试用挂载」——换完就没有了，所以重入
    是安全的，也天然做到「换不到车就下一轮接着试」。

    ``outage`` 为 True 时不换号：上游全局故障或本站事故期间把用户全换一遍，
    只会让所有人在 IP 之间乱跳。默认自己去查（10 分钟 30% 同类失败），
    运维知道是本站事故时直接传 True。
    """
    now = clock.now() if at is None else at
    if outage is None:
        outage = await health.fleet_outage(db, now) is not None
    if outage:
        return []

    def job(conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            """SELECT a.account_id FROM accounts a
               JOIN state_cards c ON c.account_id = a.account_id
               WHERE c.status = 'fault'
                 AND (EXISTS (SELECT 1 FROM seats s JOIN entitlements e
                              ON e.entitlement_id = s.entitlement_id
                              WHERE s.account_id = a.account_id AND s.state='active'
                                AND e.state='active')
                      OR EXISTS (SELECT 1 FROM trial_mounts t
                                 WHERE t.account_id = a.account_id AND t.state='active'))
               ORDER BY a.account_id""",
        ).fetchall()
        return [r[0] for r in rows]

    swapped: list[Swap] = []
    for account_id in await db.run_read(job):
        swapped.extend(await swap_for_account(db, account_id, reason="账号故障",
                                             at=now, compensate=compensate))
    return swapped


async def swap_for_account(db: Db, account_id: str, *, reason: str, at: int | None = None,
                           compensate: CompensateFn = compensate_entitlement) -> list[Swap]:
    """把一个号上的付费用户与试用用户换到健康号上。

    找不到车按 PRD Q76 的顺序退让：先同档其他车型（不加钱），再进管理员待办
    （补时继续累计，下一轮还会再试）。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> list[Swap]:
        card = conn.execute(
            "SELECT * FROM state_cards WHERE account_id=?", (account_id,)
        ).fetchone()
        if card is None:
            raise NotFound(f"账号没有状态卡: {account_id}")
        fault_reason = card["reason"] or reason
        unusable_since = card["since"]
        swaps: list[Swap] = []

        # 故障原因写进用户看到的提示里，所以提示按真实原因写（PRD Q70）：
        # 号的问题说是号的问题，官方的问题说是官方的问题，本站的问题说是本站的。
        for seat in _active_paid_seats(conn, account_id):
            target = _pick_replacement(conn, tier=seat["tier"], vehicle=seat["vehicle"],
                                       source_account_id=account_id)
            if target is None:
                _queue_no_capacity(conn, seat["user_id"], seat["entitlement_id"],
                                   f"故障号 {account_id} 上没有可用的同档车", now)
                swaps.append(Swap(seat["user_id"], seat["entitlement_id"], account_id,
                                  None, fault_reason, 0))
                continue
            comp_reason = _compensation_reason(fault_reason)
            new_seat_id = _move_paid_seat(conn, seat, target, now)
            conn.execute(
                "INSERT INTO swap_records(entitlement_id, user_id, from_account_id, to_account_id,"
                " reason, swapped_at) VALUES (?,?,?,?,?,?)",
                (seat["entitlement_id"], seat["user_id"], account_id, target, fault_reason, now),
            )
            compensated = _compensate(conn, compensate, seat["entitlement_id"],
                                      since=unusable_since, now=now,
                                      reason=comp_reason,
                                      detail=f"{fault_reason}（换到 {target}，席位 {new_seat_id}）")
            # 原号上的对话暂时打不开；原号恢复换回后，临时号上的对话变只读。
            _mark_conversations(conn, seat["user_id"], account_id, "unavailable")
            swaps.append(Swap(seat["user_id"], seat["entitlement_id"], account_id, target,
                              fault_reason, compensated))

        for mount in _active_trial_mounts(conn, account_id):
            allocate.close_trial_mount(conn, mount["id"], now)
            target = allocate.pick_trial(conn)
            if target is None:
                _queue_no_capacity(conn, mount["user_id"], None,
                                   f"故障号 {account_id} 上没有可用的试用号，请先用 Free", now)
                swaps.append(Swap(mount["user_id"], None, account_id, None, fault_reason, 0))
                continue
            conn.execute(
                "INSERT INTO trial_mounts(user_id, account_id, state, mounted_at)"
                " VALUES (?,?, 'active', ?)",
                (mount["user_id"], target, now),
            )
            swaps.append(Swap(mount["user_id"], None, account_id, target, fault_reason, 0))
        return swaps

    return await db.run_write(job)


def _pick_replacement(conn: sqlite3.Connection, *, tier: str, vehicle: int,
                      source_account_id: str) -> str | None:
    """同档同车型优先；没有就同档其他车型（不加钱，PRD Q76）。

    换号不能换回原来那个号：换号的原因是那个号坏了，回到它上面等于没换。
    """
    for candidate_vehicle in (vehicle, *(v for v in _VEHICLE_LADDER if v != vehicle)):
        try:
            target = allocate.pick_paid(conn, tier=tier, vehicle=candidate_vehicle)
        except NoCapacity:
            # 没有同档同车型的车，退一步试同档其他车型（不加钱，PRD Q76）。
            continue
        if target != source_account_id:
            return target
    return None


def _move_paid_seat(conn: sqlite3.Connection, seat: sqlite3.Row, target: str, now: int) -> int:
    """把席位挪到新车：原席位转保留（7 天不卖），新席位记一行，本属号补上。"""
    conn.execute(
        "UPDATE seats SET state='retained' WHERE id=? AND state='active'", (seat["id"],)
    )
    cur = conn.execute(
        "INSERT INTO seats(entitlement_id, account_id, state, reason, prev_seat_id, assigned_at)"
        " VALUES (?,?, 'active', 'swap', ?, ?)",
        (seat["entitlement_id"], target, seat["id"], now),
    )
    if seat["home_account_id"] is None:
        conn.execute(
            "UPDATE entitlements SET home_account_id=? WHERE entitlement_id=?",
            (seat["account_id"], seat["entitlement_id"]),
        )
    return cur.lastrowid


def _compensate(conn: sqlite3.Connection, compensate: CompensateFn, entitlement_id: str,
                *, since: int, now: int, reason: str, detail: str) -> int:
    """补时：从用户第一次无法使用算到能用上新车，按小时向上取整。"""
    seconds = ceil_hours(now - since) * 3600
    if seconds <= 0:
        return 0
    return compensate(conn, entitlement_id, seconds, reason=reason, detail=detail, at=now)


def _active_paid_seats(conn: sqlite3.Connection, account_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT s.id, s.entitlement_id, s.account_id, e.user_id, e.tier, e.vehicle,
                  e.home_account_id
           FROM seats s JOIN entitlements e ON e.entitlement_id = s.entitlement_id
           WHERE s.account_id = ? AND s.state='active' AND e.state='active'
           ORDER BY s.id""",
        (account_id,),
    ).fetchall()


def _active_trial_mounts(conn: sqlite3.Connection, account_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, user_id FROM trial_mounts WHERE account_id=? AND state='active' ORDER BY id",
        (account_id,),
    ).fetchall()


def _queue_no_capacity(conn: sqlite3.Connection, user_id: str, entitlement_id: str | None,
                       detail: str, now: int) -> None:
    """管理员待办：Dashboard 显示「正在为你安排」，补时继续累计（PRD Q76）。"""
    conn.execute(
        "INSERT INTO ops_queue(kind, subject, detail, state, created_at) VALUES (?,?,?, 'open', ?)",
        ("no_capacity", entitlement_id or user_id, detail[:200], now),
    )


def _mark_conversations(conn: sqlite3.Connection, user_id: str, account_id: str, mode: str) -> None:
    """标对话能不能打开。

    只有池子知道「这个用户的正文在哪个号上、那个号出了什么事」，所以这个标记在这里写。
    试用用户的归属键是挂载身份的摘要，不是 user_id，那部分留给 mirror。
    """
    conn.execute(
        "UPDATE conversations SET mode=? WHERE owner_id=? AND account_id=?",
        (mode, user_id, account_id),
    )


# ---------------------------------------------------------------- 换回


async def swap_back(db: Db, entitlement_id: str, *, at: int | None = None) -> Swap | None:
    """用户进入聊天时调用：原号连续正常 24 小时了，就换回去。

    不在对话进行中切换（PRD Q70）：这是「下次进入」这个动作的一部分。
    换回后原号上的旧对话可以继续聊；临时号上的对话变为只读。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> Swap | None:
        ent = conn.execute(
            "SELECT entitlement_id, user_id, home_account_id FROM entitlements WHERE entitlement_id=?",
            (entitlement_id,),
        ).fetchone()
        if ent is None:
            raise NotFound(f"权益不存在: {entitlement_id}")
        home = ent["home_account_id"]
        if home is None:
            return None
        current = conn.execute(
            "SELECT * FROM seats WHERE entitlement_id=? AND state='active' ORDER BY id DESC LIMIT 1",
            (entitlement_id,),
        ).fetchone()
        if current is None or current["account_id"] == home:
            return None
        if not _recovered(conn, home, now):
            return None

        conn.execute(
            "INSERT INTO seats(entitlement_id, account_id, state, reason, prev_seat_id, assigned_at)"
            " VALUES (?,?, 'active', 'swap_back', ?, ?)",
            (entitlement_id, home, current["id"], now),
        )
        conn.execute(
            "UPDATE seats SET state='released', released_at=? WHERE id=?", (now, current["id"])
        )
        # 原号上那个「保留」的旧席位到此结束：人已经回来了，席位不再是保留状态。
        conn.execute(
            "UPDATE seats SET state='released', released_at=?"
            " WHERE entitlement_id=? AND account_id=? AND state='retained'",
            (now, entitlement_id, home),
        )
        conn.execute(
            "UPDATE swap_records SET swapped_back_at=?"
            " WHERE entitlement_id=? AND from_account_id=? AND to_account_id=?"
            "   AND swapped_back_at IS NULL",
            (now, entitlement_id, home, current["account_id"]),
        )
        # 换回的号上，旧对话可以继续；临时号上的对话变只读（PRD Q70）。
        _mark_conversations(conn, ent["user_id"], home, "writable")
        _mark_conversations(conn, ent["user_id"], current["account_id"], "readonly")
        return Swap(ent["user_id"], entitlement_id, current["account_id"], home,
                    "原号恢复，换回", 0)

    return await db.run_write(job)


def _recovered(conn: sqlite3.Connection, account_id: str, now: int) -> bool:
    """原号连续正常 24 小时才算恢复。

    「连续」看状态卡的 since：闸口和 health 在号每次离开正常态时把它重置，
    所以 since 就是这段连续正常的起点。
    """
    row = conn.execute(
        """SELECT c.status, c.since, a.status AS lifecycle
           FROM state_cards c JOIN accounts a ON a.account_id = c.account_id
           WHERE c.account_id = ?""",
        (account_id,),
    ).fetchone()
    if row is None:
        return False
    return (row["status"] == "normal" and row["lifecycle"] == accounts.LIFECYCLE_NORMAL
            and row["since"] <= now - RECOVERY_SECONDS)


async def finalize_retentions(db: Db, *, at: int | None = None) -> list[int]:
    """保留期满、原号还没恢复：换号转为永久，释放原号上的席位。

    恢复了的号不等这里：用户下次进入时正常换回（swap_back 会收掉那个保留席位）。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> list[int]:
        rows = conn.execute(
            """SELECT s.id, s.account_id, s.entitlement_id
               FROM seats s
               WHERE s.state='retained'
               ORDER BY s.id""",
        ).fetchall()
        released: list[int] = []
        for row in rows:
            record = conn.execute(
                """SELECT swapped_at FROM swap_records
                   WHERE entitlement_id=? AND from_account_id=? AND swapped_back_at IS NULL
                   ORDER BY id DESC LIMIT 1""",
                (row["entitlement_id"], row["account_id"]),
            ).fetchone()
            if record is None or record["swapped_at"] > now - SEAT_RETENTION_SECONDS:
                continue
            if _recovered(conn, row["account_id"], now):
                continue
            conn.execute(
                "UPDATE seats SET state='released', released_at=? WHERE id=?", (now, row["id"])
            )
            released.append(row["id"])
        return released

    return await db.run_write(job)
