"""权益：一张月票的时间怎么算（方案 5.3、5.4）。

规则（PRD 04）：
  * 新购：从付款时刻起算
  * 未到期续费：从原到期日顺延（提前续费的天数不被吞）
  * 已到期或保留期内续费：从付款时刻起算（保留期不吞新购买时长）
  * 保留期：新订单统一 3 天（config.settings.retention_days）
  * 首购加赠：30 天拼车送 3 天，90 天拼车送 9 天，直接加在这次到期时间上
  * 补时：见 compensate.py

**到期时间由订单流水算出来。** ends_at 是物化的结果，但随时可以用
``replay_on()`` 从「这张月票名下的订单 + 补时」重算一遍，逐笔对得上：

    for 订单 in 这张月票名下的订单（按付款时刻，退款的不计入）:
        ends_at = max(ends_at, 付款时刻) + 订单天数 + 首购加赠

订单与月票的关联是 ``orders.entitlement_id``（schema.sql 里那一列就是为此加的）。
没有它就只能靠「同档同车型」去猜，退款、升级之后一律对不上。
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import sqlite3

from chatshare import clock, config, ids
from chatshare.commerce import offers, seats
from chatshare.commerce.compensate import apply_on as compensate_on
from chatshare.db import Db, rows
from chatshare.errors import Conflict, NotFound

# 首购加赠：天数 → 赠送天数。只有拼车参与，7 天和独享不参与（PRD PROMO-DEC-06）。
FIRST_PURCHASE_BONUS_DAYS = {30: 3, 90: 9}

STATE_ACTIVE = "active"
STATE_EXPIRED = "expired"
STATE_REVOKED = "revoked"

# orders.kind 的三个取值（schema.sql）。
KIND_PURCHASE = "purchase"
KIND_RENEWAL = "renewal"
KIND_UPGRADE = "upgrade"

_REFUNDED = "refunded"


def _retention_seconds() -> int:
    return config.settings.retention_days * clock.DAY


@dataclass(frozen=True)
class Step:
    """一笔让到期时间或车型发生变化的事。"""

    kind: str            # order / compensation / upgrade
    at: int
    detail: str
    delta_seconds: int
    ends_at: int         # 这一步**之后**的到期时间


@dataclass(frozen=True)
class Opening:
    entitlement_id: str
    created: bool
    kind: str            # purchase（新建月票）/ renewal（延长已有的）


@dataclass(frozen=True)
class Replay:
    """从订单流水重算出来的结果。"""

    ends_at: int
    vehicle: int | None          # 这张月票当前的车型；一笔有效的订单都没有时为 None
    steps: tuple[Step, ...]


@dataclass(frozen=True)
class ExpiryReport:
    expired: tuple[str, ...]    # 刚过期（席位转入保留期）
    released: tuple[str, ...]   # 保留期结束（席位释放）


# ---------- 首购加赠 ----------

def bonus_seconds_on(conn: sqlite3.Connection, *, entitlement_id: str, order) -> int:
    """这笔订单该不该加赠。

    加赠挂在这张月票的**创建订单**上（``entitlements.source_order_id``）：
    只有新开一张月票的那一笔带加赠，之后在它上面的续费不带。
    必须是拼车、且 30 或 90 天。

    为什么不按「用户第一笔付款订单」判：两笔订单可能落在同一秒（同一批回调），
    那时「第一笔」只能靠 order_id 随机排序决出，重建出来的到期时间会飘。
    挂在外键上则永远唯一、永远可查——这就是 orders.entitlement_id 存在的理由。
    """
    vehicle, days = int(order["vehicle"]), int(order["days"])
    if vehicle not in offers.SHARED or days not in FIRST_PURCHASE_BONUS_DAYS:
        return 0
    row = conn.execute("SELECT source_order_id FROM entitlements WHERE entitlement_id=?",
                       (entitlement_id,)).fetchone()
    source = None if row is None else row["source_order_id"]
    if source is None or str(source) != str(order["order_id"]):
        return 0
    return FIRST_PURCHASE_BONUS_DAYS[days] * clock.DAY


def granted_seconds_on(conn: sqlite3.Connection, *, entitlement_id: str, order) -> int:
    """这一笔买到了多少时间（含加赠）。退款扣回时用的是同一个数。"""
    return (int(order["days"]) * clock.DAY
            + bonus_seconds_on(conn, entitlement_id=entitlement_id, order=order))


# ---------- 开与续 ----------

def find_on(conn: sqlite3.Connection, user_id: str, tier: str, vehicle: int) -> sqlite3.Row | None:
    """这张月票在哪儿。续费口径：同档位 + 同车型（PRICING.md）。"""
    return conn.execute(
        "SELECT * FROM entitlements WHERE user_id=? AND tier=? AND vehicle=?"
        " AND state IN ('active','expired') ORDER BY ends_at DESC LIMIT 1",
        (user_id, tier, vehicle)).fetchone()


def open_on(conn: sqlite3.Connection, order, *, now: int) -> Opening:
    """付款开通/续费。调用方必须已经在一个写事务里，且 order 已标 paid。

    席位在这里一并落定——「钱收了、座没给」不允许出现。
    """
    paid_at = int(order["paid_at"])
    user_id, tier = str(order["user_id"]), str(order["tier"])
    vehicle = int(order["vehicle"])
    retention = _retention_seconds()
    existing = find_on(conn, user_id, tier, vehicle)

    if existing is None:
        entitlement_id = ids.entitlement_id()
        # 先把月票建出来（到期时间待算）：加赠认的是 source_order_id，得先有行。
        conn.execute(
            """INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle, source_order_id,
                                        starts_at, ends_at, retained_until, home_account_id,
                                        state, created_at)
               VALUES (?,?,?,?,?,?,0,0,?, 'active', ?)""",
            (entitlement_id, user_id, tier, vehicle, order["order_id"], paid_at,
             order["hold_account_id"], now))
        created, kind, base = True, KIND_PURCHASE, paid_at
    else:
        entitlement_id = str(existing["entitlement_id"])
        created, kind = False, KIND_RENEWAL
        # 未到期顺延；已到期或保留期内则从付款时刻重新起算（max 就是这两句话）。
        base = max(int(existing["ends_at"]), paid_at)

    ends_at = base + granted_seconds_on(conn, entitlement_id=entitlement_id, order=order)
    home = order["hold_account_id"] if created else (
        existing["home_account_id"] or order["hold_account_id"])
    conn.execute(
        "UPDATE entitlements SET ends_at=?, retained_until=?, state='active', home_account_id=?"
        " WHERE entitlement_id=?",
        (ends_at, ends_at + retention, home, entitlement_id))

    current = seats.current_on(conn, entitlement_id)
    if current is not None and current["state"] == "active":
        pass  # 续费不动座位：人还在原来的号上坐着
    elif home:
        seats.bind_on(conn, entitlement_id, str(home), reason="assign", now=now)
    return Opening(entitlement_id, created, kind)


def grant_manual_on(conn: sqlite3.Connection, *, user_id: str, tier: str, vehicle: int,
                    seconds: int, now: int, detail: str) -> str:
    """管理员/福利发的时长。有同档同车型的月票就往后接，没有就新开一张。

    走补时那条路，所以「为什么多了这段时间」永远有一行。
    """
    existing = find_on(conn, user_id, tier, vehicle)
    if existing is None:
        entitlement_id = ids.entitlement_id()
        conn.execute(
            """INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle, source_order_id,
                                        starts_at, ends_at, retained_until, home_account_id,
                                        state, created_at)
               VALUES (?,?,?,?,NULL,?,?,?,NULL,'active',?)""",
            (entitlement_id, user_id, tier, vehicle, now, now, now, now))
    else:
        entitlement_id = str(existing["entitlement_id"])
    compensate_on(conn, entitlement_id, seconds, reason="manual", detail=detail, now=now)
    return entitlement_id


async def grant_manual(db: Db, *, user_id: str, tier: str, vehicle: int, seconds: int,
                       now: int, detail: str) -> str:
    return await db.run_write(lambda conn: grant_manual_on(
        conn, user_id=user_id, tier=tier, vehicle=vehicle, seconds=seconds, now=now,
        detail=detail))


# ---------- 读 ----------

def active_on(conn: sqlite3.Connection, user_id: str, now: int, *,
              tier: str | None = None) -> list[sqlite3.Row]:
    clause = " AND tier=?" if tier else ""
    args: list[object] = [user_id, now] + ([tier] if tier else [])
    return rows(conn.execute(
        f"SELECT * FROM entitlements WHERE user_id=? AND state='active' AND ends_at>?{clause}"
        " ORDER BY ends_at DESC", args))


async def active(db: Db, user_id: str, *, now: int, tier: str | None = None) -> list[sqlite3.Row]:
    return await db.run_read(lambda conn: active_on(conn, user_id, now, tier=tier))


async def get(db: Db, entitlement_id: str) -> sqlite3.Row:
    row = await db.run_read(lambda conn: conn.execute(
        "SELECT * FROM entitlements WHERE entitlement_id=?", (entitlement_id,)).fetchone())
    if row is None:
        raise NotFound(f"权益不存在: {entitlement_id}")
    return row


def load_on(conn: sqlite3.Connection, entitlement_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM entitlements WHERE entitlement_id=?",
                       (entitlement_id,)).fetchone()
    if row is None:
        raise NotFound(f"权益不存在: {entitlement_id}")
    return row


# ---------- 过期与保留期 ----------

async def settle_expiries(db: Db, *, now: int) -> ExpiryReport:
    """到点过期 → 转入保留期；保留期结束 → 释放席位。

    由后台任务调用。每一步都只改状态，不删行。
    """
    def job(conn: sqlite3.Connection) -> ExpiryReport:
        expired = [str(r["entitlement_id"]) for r in conn.execute(
            "SELECT entitlement_id FROM entitlements WHERE state='active' AND ends_at<=?",
            (now,)).fetchall()]
        conn.execute("UPDATE entitlements SET state='expired' WHERE state='active' AND ends_at<=?",
                     (now,))
        for entitlement_id in expired:
            seats.retain_on(conn, entitlement_id, now)

        released = [str(r["entitlement_id"]) for r in conn.execute(
            "SELECT entitlement_id FROM entitlements WHERE state='expired'"
            " AND retained_until<=? AND retained_until>0", (now,)).fetchall()]
        for entitlement_id in released:
            seats.release_on(conn, entitlement_id, now)
            conn.execute("UPDATE entitlements SET retained_until=0 WHERE entitlement_id=?",
                         (entitlement_id,))
        return ExpiryReport(tuple(expired), tuple(released))

    return await db.run_write(job)


# ---------- 升级独享（方案 5.4） ----------

def upgrade_diff_minor(*, tier: str, vehicle: int, ends_at: int, now: int,
                       prices: dict[tuple[str, int], int]) -> int:
    """(独享30天价 − 原车型30天价) ÷ 30 × 剩余天数，向上取整到元。

    剩余天数含首购加赠（加赠天数已经在 ends_at 里），所以加赠那部分也按独享价补差。
    用整数分数算，不碰浮点：「向上取整到元」差一分钱都是事故。
    """
    if vehicle not in offers.SHARED:
        raise Conflict("当前车型不是拼车，没有升级差价")
    if ends_at <= now:
        raise Conflict("权益已到期，不能升级")
    solo = prices.get((tier, offers.SOLO))
    shared = prices.get((tier, vehicle))
    if solo is None or shared is None:
        raise NotFound(f"目录里缺少 {tier} 的 30 天价")
    gap = solo - shared
    if gap <= 0:
        return 0
    exact = Fraction(gap * (ends_at - now), 30 * clock.DAY)
    yuan = -((-exact.numerator) // (100 * exact.denominator))
    return int(yuan) * 100


def companions_on(conn: sqlite3.Connection, entitlement_id: str) -> list[str]:
    """同一个号上还有哪些别的付费席位。

    有人在一起拼车时，升级要另买一份新权益（方案 2.4 情况二），不能就地改车型。
    """
    row = conn.execute("SELECT home_account_id FROM entitlements WHERE entitlement_id=?",
                       (entitlement_id,)).fetchone()
    if row is None or not row["home_account_id"]:
        return []
    return [str(r[0]) for r in conn.execute(
        "SELECT entitlement_id FROM entitlements WHERE home_account_id=? AND entitlement_id<>?"
        " AND state='active'", (row["home_account_id"], entitlement_id)).fetchall()]


def price_index_on(conn: sqlite3.Connection) -> dict[tuple[str, int], int]:
    """现行 30 天价。升级差价按现行目录算，不按历史快照。"""
    return {(row["tier"], int(row["vehicle"])): int(row["price_minor"]) for row in conn.execute(
        "SELECT tier, vehicle, price_minor FROM offers WHERE listed=1 AND days=30").fetchall()}


def upgrade_target_on(conn: sqlite3.Connection, entitlement_id: str) -> tuple[str, int, int]:
    """升级订单该挂在哪个商品上：同档独享 30 天。返回 (offer_id, 差价, 车型)。"""
    entitlement = load_on(conn, entitlement_id)
    vehicle = int(entitlement["vehicle"])
    tier = str(entitlement["tier"])
    diff = upgrade_diff_minor(tier=tier, vehicle=vehicle, ends_at=int(entitlement["ends_at"]),
                              now=clock.now(), prices=price_index_on(conn))
    return offers.make_offer_id(tier, offers.SOLO, 30), diff, offers.SOLO


def apply_upgrade_on(conn: sqlite3.Connection, order, *, now: int) -> None:
    """把这笔升级订单落成车型变更。付款开通的同一个事务里调用。

    幂等：车型已经是目标车型就直接返回（重复通知不会改两次，也不报错）。
    """
    entitlement_id = str(order["entitlement_id"])
    entitlement = load_on(conn, entitlement_id)
    target = int(order["vehicle"])
    vehicle = int(entitlement["vehicle"])
    if vehicle == target:
        return
    if vehicle not in offers.SHARED:
        raise Conflict(f"这张月票不是拼车，不能升级: {vehicle}")
    others = companions_on(conn, entitlement_id)
    if others:
        raise Conflict(f"号上还有别人在拼车，升级不能生效，请转人工: {others}")
    conn.execute("UPDATE entitlements SET vehicle=? WHERE entitlement_id=?",
                 (target, entitlement_id))


async def quote_upgrade(db: Db, entitlement_id: str, *, now: int) -> int:
    row = await get(db, entitlement_id)
    prices = await offers.db_price_index(db)
    return upgrade_diff_minor(tier=str(row["tier"]), vehicle=int(row["vehicle"]),
                              ends_at=int(row["ends_at"]), now=now, prices=prices)


# ---------- 逐笔解释 ----------

def _events_on(conn: sqlite3.Connection, entitlement_id: str) -> list[tuple[int, int, sqlite3.Row]]:
    """这张月票名下的事，按发生时刻排。

    同一秒里按「订单 → 补时 → 升级」定序。同一秒内本来就分不出先后（时钟只到秒），
    定一个固定顺序是为了让重建结果稳定，不随 order_id 的随机排序飘。
    """
    events: list[tuple[int, int, sqlite3.Row]] = []
    for order in conn.execute(
            "SELECT * FROM orders WHERE entitlement_id=? ORDER BY paid_at, order_id",
            (entitlement_id,)):
        rank = 2 if str(order["kind"]) == KIND_UPGRADE else 0
        events.append((int(order["paid_at"]), rank, order))
    for comp in conn.execute("SELECT * FROM compensations WHERE entitlement_id=?",
                             (entitlement_id,)):
        events.append((int(comp["at"]), 1, comp))
    events.sort(key=lambda item: (item[0], item[1]))
    return events


def replay_on(conn: sqlite3.Connection, entitlement_id: str) -> Replay:
    """从订单流水重算到期时间与车型，并把每一步摊开。

    已退款的订单**照常列出来**（历史不能抹），但不计入时间——退款扣回正是靠这一条。
    补时按发生时刻插在订单之间，因为「先补时再续费」和「先续费再补时」算出来不一样。
    """
    ends_at = 0
    vehicle: int | None = None
    steps: list[Step] = []

    for at, _, row in _events_on(conn, entitlement_id):
        if "seconds" in row.keys():                    # 补时
            ends_at += int(row["seconds"])
            steps.append(Step("compensation", at,
                              f"补时 {row['reason']} {row['detail']}".strip(),
                              int(row["seconds"]), ends_at))
            continue

        if str(row["kind"]) == KIND_UPGRADE:
            if str(row["status"]) == _REFUNDED:
                # 退过款的升级不算数：车型要能改回去，这正是「退款回收」的一半。
                steps.append(Step("upgrade", at,
                                  f"升级 {row['tier']} → 车型 {row['vehicle']}（已退款，不计入）",
                                  0, ends_at))
                continue
            previous = vehicle
            vehicle = int(row["vehicle"])
            steps.append(Step("upgrade", at,
                              f"升级 {row['tier']} 车型 {previous} → {vehicle}", 0, ends_at))
            continue

        delta = granted_seconds_on(conn, entitlement_id=entitlement_id, order=row)
        detail = f"订单 {row['order_id']}：{row['days']} 天"
        bonus = delta - int(row["days"]) * clock.DAY
        if bonus:
            detail += f" + 首购加赠 {bonus // clock.DAY} 天"
        if str(row["status"]) == _REFUNDED:
            steps.append(Step("order", at, detail + "（已退款，不计入）", 0, ends_at))
            continue
        ends_at = max(ends_at, at) + delta
        vehicle = int(row["vehicle"])
        steps.append(Step("order", at, detail, delta, ends_at))

    return Replay(ends_at, vehicle, tuple(steps))


def timeline_on(conn: sqlite3.Connection, entitlement_id: str) -> list[Step]:
    load_on(conn, entitlement_id)                 # 不存在就抛 NotFound
    return list(replay_on(conn, entitlement_id).steps)


async def timeline(db: Db, entitlement_id: str) -> list[Step]:
    return await db.run_read(lambda conn: timeline_on(conn, entitlement_id))


# ---------- 退款回收 ----------

def apply_refund_on(conn: sqlite3.Connection, order, *, now: int) -> str:
    """退款要撤销这笔订单带出来的权益变化。

    退了钱还留着服务等于白送，而且号池容量是按付费人数算的。
    做法是「把这张月票从剩下的订单重新算一遍」——不是减去一个数，
    所以「先续费再退首购」这类顺序也自然对得上。

    返回月票的新状态：revoked（一笔都没剩）/ expired（扣回后已经到期）/ active。
    """
    entitlement_id = order["entitlement_id"]
    if not entitlement_id:
        return ""            # 没开通过的订单（关单、未付款），没有权益可撤
    replay = replay_on(conn, str(entitlement_id))

    if replay.vehicle is None and replay.ends_at <= 0:
        # 一笔支撑的订单都不剩：这张月票整个作废。
        conn.execute("UPDATE entitlements SET state=?, ends_at=0, retained_until=0"
                     " WHERE entitlement_id=?", (STATE_REVOKED, entitlement_id))
        seats.release_on(conn, str(entitlement_id), now)
        return STATE_REVOKED

    if replay.vehicle is not None and replay.vehicle != int(load_on(conn, str(entitlement_id))["vehicle"]):
        conn.execute("UPDATE entitlements SET vehicle=? WHERE entitlement_id=?",
                     (replay.vehicle, entitlement_id))

    if replay.ends_at <= now:
        # 扣回之后已经到期：按释放流程走，席位立刻放掉。
        # （号本身什么时候回池由 pool.release 决定——那要先清空记忆，是另一件事。）
        conn.execute("UPDATE entitlements SET state=?, ends_at=?, retained_until=0"
                     " WHERE entitlement_id=?",
                     (STATE_EXPIRED, replay.ends_at, entitlement_id))
        seats.release_on(conn, str(entitlement_id), now)
        return STATE_EXPIRED

    conn.execute(
        "UPDATE entitlements SET state=?, ends_at=?, retained_until=? WHERE entitlement_id=?",
        (STATE_ACTIVE, replay.ends_at, replay.ends_at + _retention_seconds(), entitlement_id))
    return STATE_ACTIVE
