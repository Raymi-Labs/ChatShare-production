"""订单的一生（方案 5.2）。

    pending ──超时 15 分钟──→ closed
       │                        │
       │ 验签通过的付款          │ 关单后钱还是到了：有空位就重开，没空位转人工
       ↓                        ↓
      paid ←────────────────────┘
       │
       ├─→ refunding ─→ refunded（并回收这笔订单带出来的权益变化）
       └─────────────→ paid（退款失败，回到已付款）

三条硬规矩：
  * **同一渠道流水只落一次**：靠 uniq_orders_txn，不靠应用层判重。
  * **付款即开通**：标已付款、开权益、绑席位三件事在同一个写事务里，
    不会出现「钱收了、座没给」的半截状态。
  * **每笔订单都记下它动的是哪张月票**：``orders.entitlement_id``。
    没有它，退款扣回、升级、逐笔解释都只能靠猜。

两种订单不新建月票，只改已有的那张：
  * ``renewal`` —— 延长 ``ends_at``。下单时就找到那张月票，占同一个座位，不再占新座。
  * ``upgrade`` —— 补差价换车型。``amount_minor`` 是差价不是全价（方案 5.4）。
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3

from chatshare import config, ids
from chatshare.commerce import benefits, entitlements, seats
from chatshare.commerce.payments import Callback
from chatshare.db import Db, rows
from chatshare.pool.allocate import pick_paid
from chatshare.errors import Conflict, NoCapacity, NotFound, OrderClosed, PaymentRejected

PENDING = "pending"
PAID = "paid"
CLOSED = "closed"
REFUNDING = "refunding"
REFUNDED = "refunded"
PROVIDER = "epay"

# 升级订单挂在「同档独享 30 天」这个目标商品上，差价按 30 天口径算（方案 5.4）。
UPGRADE_REFERENCE_DAYS = 30


@dataclass(frozen=True)
class Settlement:
    order_id: str
    outcome: str                    # paid / replayed / manual
    entitlement_id: str | None
    amount_minor: int

    @property
    def fulfilled(self) -> bool:
        return self.outcome in ("paid", "replayed")


@dataclass(frozen=True)
class Refund:
    order_id: str
    entitlement_state: str          # revoked / expired / active / ''（没有权益可撤）


# ---------- 下单 ----------

def create_on(conn: sqlite3.Connection, *, user_id: str, offer_id: str, now: int) -> str:
    offer = conn.execute("SELECT * FROM offers WHERE offer_id=? AND listed=1",
                         (offer_id,)).fetchone()
    if offer is None:
        raise NotFound(f"商品不存在或已下架: {offer_id}")

    tier, vehicle = str(offer["tier"]), int(offer["vehicle"])
    existing = entitlements.find_on(conn, user_id, tier, vehicle)
    if existing is None:
        # 新购：月票要等付款那一刻才建，所以 entitlement_id 先留空，
        # 由付款那条路径在同一个事务里回填。
        kind, entitlement_id = entitlements.KIND_PURCHASE, None
        account_id = pick_paid(conn, tier=tier, vehicle=vehicle)
    else:
        kind = entitlements.KIND_RENEWAL
        entitlement_id = str(existing["entitlement_id"])
        seat = seats.current_on(conn, entitlement_id)
        account_id = (str(seat["account_id"]) if seat is not None
                      else existing["home_account_id"]
                      or pick_paid(conn, tier=tier, vehicle=vehicle))

    order_id = ids.order_id()
    conn.execute(
        """INSERT INTO orders(order_id, user_id, offer_id, kind, entitlement_id, tier, vehicle,
                              days, amount_minor, status, created_at, hold_account_id)
           VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)""",
        (order_id, user_id, offer_id, kind, entitlement_id, tier, vehicle, int(offer["days"]),
         int(offer["price_minor"]), now, account_id))
    return order_id


async def create(db: Db, *, user_id: str, offer_id: str, now: int) -> str:
    return await db.run_write(lambda conn: create_on(
        conn, user_id=user_id, offer_id=offer_id, now=now))


def create_upgrade_on(conn: sqlite3.Connection, *, user_id: str, entitlement_id: str,
                      now: int) -> str:
    """下一笔升级补差价的订单。

    金额是差价，不是独享的全价（方案 5.4）。车上还有别人时不给下——那种情况要
    另买一份独享权益（方案 2.4 情况二），不能就地改车型把别人也改掉。
    """
    entitlement = entitlements.load_on(conn, entitlement_id)
    if str(entitlement["user_id"]) != user_id:
        raise NotFound(f"这张月票不属于这个用户: {entitlement_id}")
    others = entitlements.companions_on(conn, entitlement_id)
    if others:
        raise Conflict(f"号上还有别人在拼车，请另买一份独享权益: {others}")

    offer_id, diff, target_vehicle = entitlements.upgrade_target_on(conn, entitlement_id)
    if diff <= 0:
        raise Conflict("这个车型没有差价要补")

    order_id = ids.order_id()
    conn.execute(
        """INSERT INTO orders(order_id, user_id, offer_id, kind, entitlement_id, tier, vehicle,
                              days, amount_minor, status, created_at, hold_account_id)
           VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)""",
        (order_id, user_id, offer_id, entitlements.KIND_UPGRADE, entitlement_id,
         str(entitlement["tier"]), target_vehicle, UPGRADE_REFERENCE_DAYS, diff, now,
         entitlement["home_account_id"]))
    return order_id


async def create_upgrade(db: Db, *, user_id: str, entitlement_id: str, now: int) -> str:
    return await db.run_write(lambda conn: create_upgrade_on(
        conn, user_id=user_id, entitlement_id=entitlement_id, now=now))


# ---------- 付款开通 ----------

def _to_manual_on(conn: sqlite3.Connection, order_id: str, detail: str, now: int) -> None:
    """转人工：进待办队列，订单本身不动。已经付过的钱不许当作没付过。"""
    conn.execute(
        "INSERT INTO ops_queue(kind, subject, detail, state, created_at)"
        " VALUES ('late_payment', ?, ?, 'open', ?)", (order_id, detail, now))


def _fulfil_on(conn: sqlite3.Connection, order: sqlite3.Row, callback: Callback, *,
               account_id: str | None, now: int) -> str:
    """标已付款 + 开权益 + 绑席位 + 把订单挂到月票上。全在一个写事务里。

    先把渠道流水号写进订单：uniq_orders_txn 说不行，就说明这笔流水已经落在
    别的订单上，此时什么都还没写，整个事务会回滚。
    """
    try:
        conn.execute("UPDATE orders SET provider=?, provider_txn=? WHERE order_id=?",
                     (PROVIDER, callback.provider_txn, order["order_id"]))
    except sqlite3.IntegrityError:
        raise PaymentRejected(f"这笔渠道流水已经落过账: {callback.provider_txn}") from None

    conn.execute(
        """INSERT INTO payment_receipts(order_id, provider, provider_txn, amount_minor,
                                        paid_at, raw_digest, verified_at)
           VALUES (?,?,?,?,?,?,?)""",
        (order["order_id"], PROVIDER, callback.provider_txn, callback.amount_minor,
         callback.paid_at, callback.raw_digest, now))
    conn.execute(
        "UPDATE orders SET status='paid', provider=?, paid_at=?,"
        " hold_account_id=COALESCE(?, hold_account_id), closed_at=NULL WHERE order_id=?",
        (PROVIDER, callback.paid_at, account_id, order["order_id"]))
    paid = conn.execute("SELECT * FROM orders WHERE order_id=?", (order["order_id"],)).fetchone()

    if str(paid["kind"]) == entitlements.KIND_UPGRADE:
        entitlements.apply_upgrade_on(conn, paid, now=now)
        entitlement_id, kind = str(paid["entitlement_id"]), entitlements.KIND_UPGRADE
    else:
        opening = entitlements.open_on(conn, paid, now=now)
        entitlement_id, kind = opening.entitlement_id, opening.kind

    # 回填：下单时月票可能还不存在（新购要等付款才建），这里补上。
    # 同一条事务里的第二条 UPDATE —— 不需要为了「当场成立」把别的东西也塞进来。
    conn.execute("UPDATE orders SET kind=?, entitlement_id=? WHERE order_id=?",
                 (kind, entitlement_id, order["order_id"]))
    benefits.reward_on_payment_on(conn, str(paid["user_id"]), now=now)
    return entitlement_id


def _reopen_account_on(conn: sqlite3.Connection, order: sqlite3.Row) -> str | None:
    """关单后收款：这个座还能不能给。升级订单不占新座（拼车换独享只会腾出座位）。"""
    if str(order["kind"]) == entitlements.KIND_UPGRADE:
        return order["hold_account_id"]
    return pick_paid(conn, tier=str(order["tier"]), vehicle=int(order["vehicle"]))


def pay_on(conn: sqlite3.Connection, callback: Callback, *, now: int) -> Settlement:
    order = conn.execute("SELECT * FROM orders WHERE order_id=?",
                         (callback.order_id,)).fetchone()
    if order is None:
        raise PaymentRejected(f"订单不存在: {callback.order_id}")
    if int(order["amount_minor"]) != callback.amount_minor:
        raise PaymentRejected(
            f"金额不符: 订单 {order['amount_minor']} 分，渠道 {callback.amount_minor} 分")

    status = str(order["status"])
    if status == PAID:
        if str(order["provider_txn"]) == callback.provider_txn:
            # 渠道会把同一个通知发好几次。第二次回「已处理」，不再开通一次。
            return Settlement(str(order["order_id"]), "replayed", None, callback.amount_minor)
        _to_manual_on(conn, str(order["order_id"]),
                      f"重复付款：另一笔流水 {callback.provider_txn}", now)
        return Settlement(str(order["order_id"]), "manual", None, callback.amount_minor)
    if status in (REFUNDING, REFUNDED):
        _to_manual_on(conn, str(order["order_id"]),
                      f"已退款订单又收到付款：{callback.provider_txn}", now)
        return Settlement(str(order["order_id"]), "manual", None, callback.amount_minor)
    if status == CLOSED:
        # 关单后钱还是到了：易支付不透传超时，用户手机上的收银台可能还开着。
        try:
            account_id = _reopen_account_on(conn, order)
        except NoCapacity:
            _to_manual_on(conn, str(order["order_id"]), "关单后收款但没有空位，转人工退款", now)
            return Settlement(str(order["order_id"]), "manual", None, callback.amount_minor)
    elif status == PENDING:
        account_id = order["hold_account_id"]
    else:
        raise PaymentRejected(f"订单状态不允许付款: {status}")

    entitlement_id = _fulfil_on(conn, order, callback, account_id=account_id, now=now)
    return Settlement(str(order["order_id"]), "paid", entitlement_id, callback.amount_minor)


async def pay(db: Db, callback: Callback, *, now: int) -> Settlement:
    """收到验签通过的付款事实 → 结算。outcome='paid' 才代表这次真的开通了。"""
    return await db.run_write(lambda conn: pay_on(conn, callback, now=now))


# ---------- 超时关单 ----------

async def close_expired(db: Db, *, now: int) -> list[str]:
    """待支付超过 15 分钟的订单关掉（PRD Q46）。由后台任务调用。"""
    def job(conn: sqlite3.Connection) -> list[str]:
        limit = config.settings.order_pending_seconds
        due = [str(row["order_id"]) for row in conn.execute(
            "SELECT order_id FROM orders WHERE status='pending' AND created_at + ? <= ?",
            (limit, now)).fetchall()]
        conn.execute(
            "UPDATE orders SET status='closed', closed_at=?"
            " WHERE status='pending' AND created_at + ? <= ?", (now, limit, now))
        return due

    return await db.run_write(job)


# ---------- 退款 ----------

def _transition_on(conn: sqlite3.Connection, order_id: str, *, from_state: str,
                   to_state: str, now: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        raise NotFound(f"订单不存在: {order_id}")
    if str(row["status"]) != from_state:
        raise Conflict(f"订单当前是 {row['status']}，不能变成 {to_state}")
    conn.execute("UPDATE orders SET status=?, closed_at=? WHERE order_id=?",
                 (to_state, now if to_state == REFUNDED else None, order_id))
    return conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()


async def mark_refunding(db: Db, order_id: str, *, now: int) -> None:
    await db.run_write(lambda conn: _transition_on(
        conn, order_id, from_state=PAID, to_state=REFUNDING, now=now))


async def mark_refund_failed(db: Db, order_id: str, *, now: int) -> None:
    """渠道拒绝退款：钱没退回去，订单回到已付款，权益不动。"""
    await db.run_write(lambda conn: _transition_on(
        conn, order_id, from_state=REFUNDING, to_state=PAID, now=now))


async def mark_refunded(db: Db, order_id: str, *, now: int) -> Refund:
    """退款成功：改状态，并在同一条事务里回收这笔订单带出来的权益变化。

    退了钱还留着服务等于白送，而且号池容量是按付费人数算的。
    """
    def job(conn: sqlite3.Connection) -> Refund:
        order = _transition_on(conn, order_id, from_state=REFUNDING,
                               to_state=REFUNDED, now=now)
        state = entitlements.apply_refund_on(conn, order, now=now)
        return Refund(order_id, state)

    return await db.run_write(job)


# ---------- 读 ----------

async def get(db: Db, order_id: str) -> sqlite3.Row:
    row = await db.run_read(lambda conn: conn.execute(
        "SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone())
    if row is None:
        raise NotFound(f"订单不存在: {order_id}")
    return row


async def for_user(db: Db, user_id: str) -> list[sqlite3.Row]:
    return await db.run_read(lambda conn: rows(conn.execute(
        "SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC, order_id",
        (user_id,))))


async def manual_queue(db: Db) -> list[sqlite3.Row]:
    """待人工处理的款项（关单后收款没空位、重复付款、退款后重放）。"""
    return await db.run_read(lambda conn: rows(conn.execute(
        "SELECT * FROM ops_queue WHERE kind='late_payment' AND state='open'"
        " ORDER BY created_at")))


async def closes_at(db: Db, order_id: str) -> int:
    """待支付订单的关闭时刻。"""
    order = await get(db, order_id)
    if str(order["status"]) != PENDING:
        raise OrderClosed(f"订单不是待支付状态: {order_id}")
    return int(order["created_at"]) + config.settings.order_pending_seconds
