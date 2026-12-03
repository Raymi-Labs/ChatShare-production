"""订单的一生。

    pending ──15 分钟──→ closed
       │                   │
       │ 验签通过的付款       │ 关单之后钱还是到了
       ↓                   ↓
      paid ←───────────────┘

## 三条硬规矩

**一、同一笔渠道流水只落一次。** 靠 `uniq_orders_txn` 这个唯一索引，
不靠应用层判重。渠道重发回调是常态，而写在代码里的判重总有一条路径绕过去。
而且付款时**先写流水号**，让唯一索引在动任何别的东西之前就中止整个事务。

**二、付款即开通。** 标已付款、开权益、绑席位三件事在**同一个写事务**里。
「钱收了、座没给」这个状态不允许存在——它不是一个需要补偿的中间态，
而是一个我们拒绝让它出现的状态。

**三、每笔订单记下它动的是哪张权益**（`orders.entitlement_id`）。
没有它就答不了「这张权益为什么是现在这个到期时间」，而权益要能永久逐笔解释。

## `paid_at` 用服务器自己的时钟

不用回调里的时间戳。上一版核实过（`v2/.../payments.py` 标注「R4 已核实」）：
易支付的回调体里**没有可信的付款时间字段**。信回调的字段等于让用户自己挑
生效日期——而到期时间是从 `paid_at` 算的。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass

from . import allocate, clock, entitlements, ids, offers, ops, seats, serviceability, upgrade
from .db import one
from .errors import Conflict, Denied, NotFound, PaymentRejected, SoldOut

PENDING = "pending"
PAID = "paid"
CLOSED = "closed"

PURCHASE = "purchase"
RENEWAL = "renewal"

# 待支付多久自动关闭。PRD 04：15 分钟（旧系统是 30 分钟）。
# 支付渠道的付款超时必须不长于这个数，否则用户会对一张已关闭的订单付款。
PENDING_SECONDS = 15 * clock.MINUTE

# mock 支付的渠道名。接真支付宝时换成 'alipay'，其余逻辑不动——
# 这正是 mock 的意义：状态机、开卡、过期全部是真的。
MOCK = "mock"


@dataclass(frozen=True)
class Order:
    order_id: str
    user_id: str
    offer_id: str
    kind: str
    entitlement_id: str | None
    tier: str
    seats: int
    days: int
    amount_minor: int
    status: str
    created_at: int
    paid_at: int
    hold_seat: str
    # 占位占在哪个号上。空串表示这次下单没占座（续费回原座）。
    hold_account_id: str = ""
    # 退款。**和 `status` 是两条轴**：一笔订单可以既已付款又已退款，
    # 把它塞进状态枚举里就需要重建整张表（见迁移 0002）。
    refunded_at: int = 0
    refunded_minor: int = 0
    # 「退款处理中」。钱在渠道后台手动退，所以从答应退到钱出去有一段真空，
    # 这一列是给用户看的那一格进度（见迁移 0009）。**它不动账**。
    refund_claimed_at: int = 0
    # 渠道与渠道流水号。后台要按流水号查（用户报的是支付宝账单里那串数），
    # 而 `manual-` 开头的那些是人工补单留下的痕迹。
    provider: str = ""
    provider_txn: str = ""
    # 升级单：从几人车升上来的（0 = 不是升级单）。见迁移 0007。
    upgraded_from: int = 0

    @property
    def yuan(self) -> str:
        if self.amount_minor % 100 == 0:
            return f"¥{self.amount_minor // 100}"
        return f"¥{self.amount_minor / 100:.2f}"

    @property
    def refund_state(self) -> str:
        """退款这条轴上的位置：`''` 没退 / `'claimed'` 处理中 / `'refunded'` 已退。

        **三张页面（列表、详情、后台）都读这一个属性**，而不是各自去比那两个
        时间戳：判据要的是「列表上也能看出退款」，而三处各写一遍的后果是
        迟早有一处忘记跟着改，于是同一个订单在两张页面上说法不同。
        """
        if self.refunded_at:
            return "refunded"
        if self.refund_claimed_at:
            return "claimed"
        return ""


def _row_to(row: sqlite3.Row) -> Order:
    return Order(
        order_id=row["order_id"], user_id=row["user_id"], offer_id=row["offer_id"],
        kind=row["kind"], entitlement_id=row["entitlement_id"], tier=row["tier"],
        seats=row["seats"], days=row["days"], amount_minor=row["amount_minor"],
        status=row["status"], created_at=row["created_at"], paid_at=row["paid_at"],
        hold_seat=row["hold_seat"], hold_account_id=row["hold_account_id"],
        refunded_at=row["refunded_at"], refunded_minor=row["refunded_minor"],
        refund_claimed_at=row["refund_claimed_at"],
        provider=row["provider"], provider_txn=row["provider_txn"],
        upgraded_from=row["upgraded_from"],
    )


def get_on(conn: sqlite3.Connection, order_id: str) -> Order:
    row = one(conn, "SELECT * FROM orders WHERE order_id=?", order_id)
    if row is None:
        raise NotFound("订单不存在")
    return _row_to(row)


def of_user_on(conn: sqlite3.Connection, user_id: str) -> list[Order]:
    rows = conn.execute(
        "SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC", (user_id,)
    ).fetchall()
    return [_row_to(row) for row in rows]


def exists_on(conn: sqlite3.Connection, order_id: str) -> bool:
    """这个订单号在不在库里。

    **只回答存在与否，不返回内容。** 用在「付款后跳回来」那条路上：那里的
    订单号来自查询串（也就是来自任何人），所以它只配用来决定「跳回订单页
    还是跳回列表」——一个不存在的号不该把用户带到一个空页面上。
    """
    return one(conn, "SELECT 1 FROM orders WHERE order_id=?", order_id) is not None


def create_on(conn: sqlite3.Connection, user_id: str, offer_id: str,
              at: int) -> Order:
    """下单。

    这里就决定了是续费还是新买：同档位同席位数已有权益 → 续费。
    续费**不占新座**（它要回原座），新买要先拿一个空位占上。

    占位占的是**号上的位子**，两个字符串一起写进订单。只记席位号的写法在
    多号之后答不了「seat-2 是哪个号的」——而付款时兑现的正是这两个值。

    售罄在这一步挡住。PRD Q44 明确要「售罄不能下单付款」——
    这推翻了更早批准的「先付款再分配」，因为后者会产生「已付款、等待分配」
    这种需要人工逐单处理的状态。
    """
    offer = offers.get_on(conn, offer_id)
    if offer is None:
        raise NotFound("这个商品不在售")

    existing = entitlements.find_on(conn, user_id, offer.tier, offer.seats)
    kind = RENEWAL if existing is not None else PURCHASE

    hold_account, hold = "", ""
    if kind == PURCHASE:
        # 下单即占座，避免并发超卖。关单或付款时这个占位自然失效
        # （关单清空它；付款时转成正式绑定）。
        hold_account, hold = allocate.reserve_on(
            conn, offer.tier, offer.seats, offer.exclusive)   # 没位子直接 SoldOut
    elif not existing.in_retention(at) and existing.ends_at <= at:
        # 保留期已过的「续费」其实是重新买，位子可能已经被卖掉了。
        # 这里先确认有位子，否则用户付了钱才发现没座。
        if seats.seat_on(conn, existing.entitlement_id) is None:
            hold_account, hold = allocate.reserve_on(
                conn, offer.tier, offer.seats, offer.exclusive)

    order_id = ids.order()
    conn.execute(
        """INSERT INTO orders(order_id, user_id, offer_id, kind, entitlement_id,
                              tier, seats, days, amount_minor, status,
                              provider, created_at, hold_seat, hold_account_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (order_id, user_id, offer_id, kind,
         existing.entitlement_id if existing else None,
         offer.tier, offer.seats, offer.days, offer.price_minor, PENDING,
         MOCK, at, hold, hold_account),
    )
    return get_on(conn, order_id)


def rights_version_on(conn, entitlement_id):
    entitlement = dict(conn.execute("SELECT * FROM entitlements WHERE entitlement_id=?", (entitlement_id,)).fetchone())
    orders = [tuple(r) for r in conn.execute("SELECT order_id,days,paid_at,refunded_at,refunded_minor FROM orders WHERE entitlement_id=? AND status='paid' ORDER BY order_id", (entitlement_id,))]
    compensation = [tuple(r) for r in conn.execute("SELECT * FROM compensations WHERE entitlement_id=? ORDER BY compensation_id", (entitlement_id,))]
    return hashlib.sha256(json.dumps([entitlement, orders, compensation], sort_keys=True).encode()).hexdigest()


def settle_payment_on(conn, order, txn, amount, at, provider, reason):
    conn.execute("INSERT INTO payment_settlements(order_id,provider_txn,amount_minor,reason,created_at) VALUES(?,?,?,?,?)",
                 (order.order_id, txn, amount, reason, at))
    conn.execute("UPDATE orders SET status='closed',closed_at=?,hold_seat='',hold_account_id='',provider_txn=?,provider=COALESCE(NULLIF(?,''),provider),refund_claimed_at=? WHERE order_id=?",
                 (at, txn, provider, at, order.order_id))
    ops.enqueue_on(conn, "payment_refund_required", order.order_id, reason, at)
    return get_on(conn, order.order_id)


def complete_settlement_on(conn, order_id, amount_minor, actor, at):
    """Record an externally completed full refund without touching entitlements."""
    from . import audit
    settlement = one(conn, "SELECT * FROM payment_settlements WHERE order_id=?", order_id)
    if settlement is None or amount_minor != settlement["amount_minor"] or not actor:
        raise Denied("退款金额必须与待结算款项一致")
    if settlement["state"] == "refunded":
        return get_on(conn, order_id)
    if settlement["state"] != "refund_required":
        raise Denied("结算状态不可退款")
    conn.execute("UPDATE payment_settlements SET state='refunded',refunded_minor=?,completed_at=?,completed_by=? WHERE order_id=?",
                 (amount_minor, at, actor, order_id))
    conn.execute("UPDATE orders SET refunded_at=?,refunded_minor=?,refund_claimed_at=0 WHERE order_id=?",
                 (at, amount_minor, order_id))
    conn.execute("UPDATE ops_queue SET state='done',closed_at=?,closed_by=? WHERE kind='payment_refund_required' AND ref=? AND state='open'",
                 (at, actor, order_id))
    audit.record_on(conn, actor, "payment.settlement_refunded", order_id, str(amount_minor) + " 分", at)
    return get_on(conn, order_id)


def create_upgrade_on(conn: sqlite3.Connection, user_id: str,
                      entitlement_id: str, at: int) -> Order:
    """拼车升独享的差价单。**不占新座**（能原地升就是原地，不能就要一个新座）。

    补多少钱是 `upgrade.py` 的事，这里只负责把它变成一张订单。三条：

      * 只能是**还在用**的票（到期/保留期里的票不能用差价升——那时候「剩余天数」
        是 0，差价是 0，而用户真正要的是重新买一张独享）；
      * 差价算出来是 0 就拒绝（价格表被改过、或者独享比原车型还便宜）；
      * 车上还有别人 → 走「另买一个独享」那条路，所以在**下单时**就占一个空号
        （和买新车一样：先占位，付款时兑现）。

    `days=0` 是有意的：升级单不改变到期时间，它换的是车型。
    """
    from . import upgrade

    ent = entitlements.get_on(conn, entitlement_id)
    if ent.user_id != user_id:
        raise Denied("这不是你的席位")
    if not ent.usable(at):
        raise Denied("这张票已经到期了，重新买一张独享比补差价更合适")
    if ent.seats <= offers.EXCLUSIVE_SEATS:
        raise Denied("你已经是独享了")
    if ent.tier == "free":
        # 免费票的「原车型价」是 0，差价会按十年剩余天数算出一笔荒唐的钱。
        # 而且这条路的终点本来就是「买一张独享」，不需要绕道差价公式。
        raise Denied("免费席位不参与升级——直接买一张独享就行，比补差价便宜")

    remaining = ent.ends_at - at
    fee = upgrade.upgrade_fee_minor(conn, ent.tier, ent.seats, remaining)
    if fee <= 0:
        raise Denied("现在升级不用补差价，直接找客服换就行")

    where = seats.seat_on(conn, entitlement_id)
    in_place = where is not None and upgrade.can_upgrade_in_place(conn, where.account_id)

    hold_account, hold = "", ""
    if in_place:
        # Reserve the exclusive capacity on the current car until payment/expiry.
        hold_account, hold = where.account_id, where.seat
    else:
        hold_account, hold = allocate.reserve_on(conn, ent.tier,
                                                 offers.EXCLUSIVE_SEATS,
                                                 exclusive=True)

    order_id = ids.order()
    conn.execute(
        """INSERT INTO orders(order_id, user_id, offer_id, kind, entitlement_id,
                              tier, seats, days, amount_minor, status, provider,
                              created_at, hold_seat, hold_account_id, upgraded_from)
           VALUES (?,?,?,?,?,?,?,0,?,?,?,?,?,?,?)""",
        (order_id, user_id, _upgrade_offer_id(conn, ent.tier), RENEWAL,
         entitlement_id, ent.tier, offers.EXCLUSIVE_SEATS, fee, PENDING, MOCK,
         at, hold, hold_account, ent.seats),
    )
    conn.execute("INSERT INTO upgrade_quotes VALUES(?,?,?,?)",
                 (order_id, ent.entitlement_id, rights_version_on(conn, ent.entitlement_id), ent.ends_at))
    return get_on(conn, order_id)


def _upgrade_offer_id(conn: sqlite3.Connection, tier: str) -> str:
    """升级单挂在哪一项商品上。

    `offer_id` 有外键，所以不能留空；而升级**不是一个商品**（它的价格是算出来的
    差价），所以挂到 30 天的独享那一项上——它是这一单的目标车型，价格不会用到
    （用的是 `amount_minor`）。后台看订单时能看出「升到独享」这件事。
    """
    return offers.offer_id_of(tier, offers.EXCLUSIVE_SEATS, offers.DEFAULT_DAYS)


def pay_on(conn: sqlite3.Connection, order_id: str, txn: str, amount_minor: int,
           at: int, provider: str = "") -> Order:
    """收到付款：标已付款、开权益、绑席位，**一个事务**。

    `at` 是服务器的时钟，不是渠道报的时间（见模块文档）。

    重放保护分两层：先写流水号让唯一索引拦住同一笔流水的重复回调，
    再按订单当前状态分支。两层都要，因为渠道可能用**不同的流水号**
    重发同一个订单（那是渠道的 bug，但我们得活下来）。
    """
    order = get_on(conn, order_id)

    if order.amount_minor != amount_minor:
        # 金额不符**不能当成付款失败**——钱可能真的收了。
        # 一律不开通、转人工。
        raise PaymentRejected(
            f"金额不符：订单 {order.yuan}，收到 {amount_minor / 100:.2f} 元")

    settlement = one(conn, "SELECT * FROM payment_settlements WHERE order_id=?", order_id)
    if settlement is not None:
        if settlement["provider_txn"] != txn:
            raise Conflict("payment already awaiting settlement")
        return order

    if order.status == PAID:
        existing_txn = one(conn, "SELECT provider_txn FROM orders WHERE order_id=?",
                           order_id)["provider_txn"]
        if existing_txn == txn:
            return order          # 渠道重发同一笔，已经开通过了
        raise Conflict("这笔订单已经付过款了，新的付款请联系客服处理")

    if order.entitlement_id:
        current = entitlements.get_on(conn, order.entitlement_id)
        if order.upgraded_from:
            quote = one(conn, "SELECT * FROM upgrade_quotes WHERE order_id=?", order_id)
            if (quote is None or quote["rights_version"] != rights_version_on(conn, order.entitlement_id)
                    or quote["quoted_ends_at"] != current.ends_at or current.seats != order.upgraded_from
                    or current.tier != order.tier):
                return settle_payment_on(conn, order, txn, amount_minor, at, provider, "upgrade quote expired; refund or requote required")
        if not order.upgraded_from and (current.seats != order.seats or current.tier != order.tier):
            # Fulfil the paid product as a separate purchase, never extend a
            # more expensive entitlement with an old renewal price.
            conn.execute("UPDATE orders SET kind='purchase',entitlement_id=NULL WHERE order_id=?", (order_id,))
            order = get_on(conn, order_id)

    target = order.hold_account_id
    if not target and order.entitlement_id:
        binding = seats.seat_on(conn, order.entitlement_id)
        target = binding.account_id if binding else ""
    if target and serviceability.get_on(conn, target) is None:
        return settle_payment_on(conn, order, txn, amount_minor, at, provider,
                                 "reserved account unavailable; refund required")

    # **先写流水号。** 唯一索引在这里中止整个事务，比后面任何一步都早——
    # 所以不会出现「权益开了、流水号没写上」的半截状态。
    #
    # `provider` 也在这里落：它是**这一次结算**是从哪条路进来的。下单时写的那个值
    # （`MOCK`）只是默认，真实回调来了就该改成渠道名——不写的话，对账时每一单
    # 都显示「mock」，而「这笔钱是支付宝收的还是人工补的」正是对账要答的第一个问题。
    conn.execute("SAVEPOINT fulfilment")
    try:
        try:
            conn.execute(
                "UPDATE orders SET provider=COALESCE(NULLIF(?, ''), provider),"
                " provider_txn=?, status=?, paid_at=?, closed_at=0 WHERE order_id=?",
                (provider, txn, PAID, at, order_id),
            )
        except sqlite3.IntegrityError as exc:
            raise Conflict("这笔付款流水已经处理过了") from exc

        if order.upgraded_from:
            # **升级单不改到期时间，它换车型。** 见 `create_upgrade_on`。
            ent = upgrade_apply_on(conn, order, at)
        elif order.kind == RENEWAL and order.entitlement_id:
            ent = entitlements.extend_on(conn, order.entitlement_id, at,
                                         account_id=order.hold_account_id, seat=order.hold_seat)
        else:
            ent = entitlements.open_on(conn, order.user_id, order.tier, order.seats,
                                       order_id, at)
            # 兑现下单时占的那个位子。订单里没有占位（迁移来的旧单、或者下单时
            # 席位还在）就现挑一个。兑现而不是重挑：用户下单时看到的是哪辆车，
            # 付款后就该是哪辆车。
            allocate.assign_on(conn, ent.entitlement_id, order.tier, order.seats,
                               exclusive=order.seats == offers.EXCLUSIVE_SEATS, at=at,
                               account_id=order.hold_account_id, seat=order.hold_seat)

    except SoldOut:
        conn.execute("ROLLBACK TO fulfilment")
        conn.execute("RELEASE fulfilment")
        return settle_payment_on(conn, order, txn, amount_minor, at, provider,
                                 "reserved capacity unavailable; refund required")
    conn.execute("RELEASE fulfilment")

    # 占位转成了正式绑定，清掉——否则它会被当成「还有一笔待支付占着座」。
    conn.execute("UPDATE orders SET hold_seat='', hold_account_id='' WHERE order_id=?",
                 (order_id,))
    return get_on(conn, order_id)


def claim_refund_on(conn: sqlite3.Connection, order_id: str, at: int) -> Order:
    """标记「退款处理中」：**给用户看的进度，不动账**。

    钱是在渠道后台手动退的（这一期没有渠道退款接口），所以从「我们答应了退」
    到「钱真的退出去」之间有一段时间。这段时间里用户的订单页上原本什么变化
    都没有，来问就得到一句客服嘴上的「在退了」——判据要的是页面上有这一格。

    三件事**都不做**：不重算到期时间、不放座、不改 `status`。钱还没走，
    权益就该照常到它原来的到期日为止；一旦这里顺手放了座，一个没谈成的退款
    就变成了真的损失。放座只发生在 `refund_on` 里。

    幂等：已经标记过就原样返回（第二次点不该刷新那个时间）。
    """
    order = get_on(conn, order_id)
    if order.status != PAID:
        raise Denied("只有已付款的订单才能标记退款")
    if order.refunded_at:
        raise Denied("这笔已经退款了")
    if order.refund_claimed_at:
        return order
    conn.execute("UPDATE orders SET refund_claimed_at=? WHERE order_id=?", (at, order_id))
    return get_on(conn, order_id)


def unclaim_refund_on(conn: sqlite3.Connection, order_id: str) -> Order:
    """撤销那个标记：退款没谈成，或者点错了。

    没有这一条的话，一次误点会让用户的订单页**永远**停在「退款处理中」，
    而后台除了把退款做完没有别的办法把它收回——那是在用一次真退款
    去擦掉一次误操作。
    """
    order = get_on(conn, order_id)
    if order.refunded_at:
        raise Denied("这笔已经退款了，标记撤不掉")
    conn.execute("UPDATE orders SET refund_claimed_at=0 WHERE order_id=?", (order_id,))
    return get_on(conn, order_id)


def refund_on(conn: sqlite3.Connection, order_id: str, at: int) -> tuple[Order, seats.Seat | None]:
    """把钱退掉：记下退款时间，然后**重算**这张权益。

    退款不改 `status`——「已付款」和「已退款」是两条轴（一笔订单可以两者都是）。
    重算时跳过已退款的订单，所以：

      * 两笔订单退掉一笔 → 到期时间缩回只算剩下的那笔；
      * 全退干净 → 权益作废，**席位立刻放出来**（见 `_apply_replay`）。

    返回 `(订单, 放掉的席位号)`。放座通知由调用方发——这个函数在写事务里，
    发不了网络请求。
    """
    order = get_on(conn, order_id)
    if order.status != PAID:
        raise Denied("只有已付款的订单才能退款")
    already = one(conn, "SELECT refunded_at FROM orders WHERE order_id=?", order_id)
    if already is not None and already["refunded_at"]:
        return order, None                    # 幂等：退过一次就不再动账

    if order.upgraded_from and order.entitlement_id:
        later = one(conn, """SELECT 1 FROM orders WHERE entitlement_id=? AND order_id<>?
                    AND status='paid' AND refunded_at=0 AND (paid_at>? OR (paid_at=? AND upgraded_from=0 AND seats=1))""",
                    order.entitlement_id, order_id, order.paid_at, order.paid_at)
        if later is not None:
            raise Denied("升级后已有交易，请先结算后续订单再退升级款")
        conn.execute("UPDATE entitlements SET seats=? WHERE entitlement_id=?", (order.upgraded_from, order.entitlement_id))
        conn.execute("UPDATE seat_bindings SET vehicle=? WHERE entitlement_id=? AND state IN ('active','retained')",
                     (order.upgraded_from, order.entitlement_id))
        current_seat = seats.seat_on(conn, order.entitlement_id)
        if current_seat is not None:
            conn.execute("UPDATE accounts SET exclusive_user=NULL WHERE account_id=?", (current_seat.account_id,))

    conn.execute("UPDATE orders SET refunded_at=?, refunded_minor=? WHERE order_id=?",
                 (at, order.amount_minor, order_id))
    released = None
    if order.entitlement_id:
        # 放座前后各问一次。判据是「刚才还占着、现在不占了」——
        # 不是「状态是不是 revoked」：保留期内退掉一笔的权益仍然是 expired，
        # 而那张票的位子已经不该再留着了。
        was = seats.seat_on(conn, order.entitlement_id)
        entitlements._apply_replay(conn, order.entitlement_id, at)
        if was is not None and seats.seat_on(conn, order.entitlement_id) is None:
            released = was
    return get_on(conn, order_id), released


def upgrade_apply_on(conn: sqlite3.Connection, order: Order,
                     at: int) -> entitlements.Entitlement:
    """把一张升级单兑现：车上只有他 → 原地升；还有别人 → 换到一个空号上独享。

    两条路的共同点是**这张票的车型变成 1**，而到期时间一个字都不动
    （升级单的 `days` 是 0，重算不会给它加天数）。

    另一件必须做的事：不是原地升的时候，旧号上这个人那些对话要标成只读
    （PRD 05 Q53），并且**把旧席位返回给调用方**去通知镜像忘掉它——
    漏了这一半，下一个人买进那个号会看到他的对话。
    """
    ent = entitlements.get_on(conn, order.entitlement_id)
    where = seats.seat_on(conn, order.entitlement_id)
    old: seats.Seat | None = None

    if where is not None and upgrade.can_upgrade_in_place(conn, where.account_id):
        # 原地升：把这个号标成他的独享，然后把这张票的车型改成 1。
        # 名额检查在别处（`_candidates` 不派独享号），所以这里只落事实。
        conn.execute("UPDATE accounts SET exclusive_user=? WHERE account_id=?",
                     (ent.user_id, where.account_id))
        conn.execute("UPDATE seat_bindings SET vehicle=? WHERE entitlement_id=?"
                     " AND state IN ('active','retained')",
                     (offers.EXCLUSIVE_SEATS, ent.entitlement_id))
    else:
        old = seats.release_on(conn, order.entitlement_id, at=at)
        if old is not None:
            conn.execute(
                """UPDATE conversations SET mode='readonly'
                   WHERE account_id=? AND seat=? AND user_id=?""",
                (old.account_id, old.seat, ent.user_id))
        allocate.assign_on(conn, ent.entitlement_id, ent.tier,
                           offers.EXCLUSIVE_SEATS, exclusive=True, at=at,
                           account_id=order.hold_account_id, seat=order.hold_seat)

    conn.execute("UPDATE entitlements SET seats=? WHERE entitlement_id=?",
                 (offers.EXCLUSIVE_SEATS, ent.entitlement_id))
    return entitlements._apply_replay(conn, ent.entitlement_id, at)


def close_expired_on(conn: sqlite3.Connection, at: int) -> int:
    """关掉超时的待支付订单，返回关了几笔。后台任务调用。

    关单会清掉占位，位子立刻可以卖给别人。
    """
    held_accounts = [r[0] for r in conn.execute(
        "SELECT DISTINCT hold_account_id FROM orders WHERE status=? AND created_at<=? AND hold_seat<>''",
        (PENDING, at - PENDING_SECONDS))]
    cur = conn.execute(
        """UPDATE orders SET status=?, closed_at=?, hold_seat=''
           WHERE status=? AND created_at <= ?""",
        (CLOSED, at, PENDING, at - PENDING_SECONDS),
    )
    for account_id in held_accounts:
        seats.reclaim_exclusive_on(conn, account_id)
    return cur.rowcount


def pending_of_on(conn: sqlite3.Connection, user_id: str, at: int) -> Order | None:
    """这个用户有没有还在等付款的订单。Dashboard 要显示「有一笔订单正在确认」。"""
    row = conn.execute(
        """SELECT * FROM orders WHERE user_id=? AND status=? AND created_at > ?
           ORDER BY created_at DESC LIMIT 1""",
        (user_id, PENDING, at - PENDING_SECONDS),
    ).fetchone()
    return _row_to(row) if row else None
