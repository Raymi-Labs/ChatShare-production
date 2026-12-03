"""权益的时间（方案 5.3、5.4）：起算、顺延、保留期、加赠、升级、退款回收。"""
import asyncio

import pytest

from chatshare import clock, config
from chatshare.commerce import entitlements, offers, orders, payments, seats
from chatshare.errors import Conflict

ACCOUNT = "a_test0000000000000001"
ACCOUNT2 = "a_test0000000000000002"


def run(coro):
    return asyncio.run(coro)


def make_user(db, user_id="u_test00000000000001"):
    with db.write() as conn:
        conn.execute("INSERT INTO users(user_id, email, password_hash, created_at)"
                     " VALUES (?,?,?,?)", (user_id, f"{user_id}@example.com", "x", clock.now()))
    return user_id


def pay(db, order_id, *, txn=None):
    order = run(orders.get(db, order_id))
    callback = payments.Callback(order_id=order_id, provider_txn=txn or f"T-{order_id}",
                                 amount_minor=int(order["amount_minor"]), paid_at=clock.now(),
                                 method="alipay", raw_digest="d")
    return run(orders.pay(db, callback, now=clock.now()))


def buy(db, user_id, offer_id):
    """下一单并付款。返回 (entitlement_id, order_id)。"""
    order_id = run(orders.create(db, user_id=user_id, offer_id=offer_id, now=clock.now()))
    return pay(db, order_id).entitlement_id, order_id


def upgrade(db, user_id, entitlement_id):
    """买一笔升级补差价并付款。返回 (order_id, 差价)。"""
    order_id = run(orders.create_upgrade(db, user_id=user_id, entitlement_id=entitlement_id,
                                         now=clock.now()))
    order = run(orders.get(db, order_id))
    assert order["kind"] == "upgrade"
    pay(db, order_id, txn=f"U-{order_id}")
    return order_id, int(order["amount_minor"])


def refund(db, order_id):
    run(orders.mark_refunding(db, order_id, now=clock.now()))
    return run(orders.mark_refunded(db, order_id, now=clock.now()))


@pytest.fixture
def buyer(db, seed):
    run(offers.sync(db))
    seed(ACCOUNT)
    return make_user(db)


@pytest.fixture
def buyer_with_two_cars(db, seed):
    """两台车：号池规定同一个号上的席位车型一致，换车型就得有别的空号。"""
    run(offers.sync(db))
    seed(ACCOUNT)
    seed(ACCOUNT2)
    return make_user(db)


def test_新购从付款起算(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-7d")
    entitlement = run(entitlements.get(db, entitlement_id))
    assert entitlement["starts_at"] == clock.now()
    assert entitlement["ends_at"] == clock.now() + 7 * clock.DAY
    assert entitlement["state"] == "active"


def test_保留期是3天(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    entitlement = run(entitlements.get(db, entitlement_id))
    assert entitlement["retained_until"] == entitlement["ends_at"] + 3 * clock.DAY
    assert config.settings.retention_days == 3


@pytest.mark.parametrize("offer_id,bonus_days", [("plus-5-30d", 3), ("plus-3-90d", 9),
                                                 ("plus-5-7d", 0), ("plus-1-30d", 0)])
def test_首购加赠只给拼车的30与90天(db, buyer, offer_id, bonus_days):
    entitlement_id, order_id = buy(db, buyer, offer_id)
    entitlement = run(entitlements.get(db, entitlement_id))
    days = int(run(orders.get(db, order_id))["days"])
    assert entitlement["ends_at"] == clock.now() + (days + bonus_days) * clock.DAY


def test_加赠只给第一笔订单(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    first_end = run(entitlements.get(db, entitlement_id))["ends_at"]
    assert first_end == clock.now() + 33 * clock.DAY                  # 30 天 + 加赠 3 天
    clock.advance(clock.DAY)
    same, _ = buy(db, buyer, "plus-5-30d")
    assert same == entitlement_id                                     # 续费落在同一张月票上
    assert run(entitlements.get(db, same))["ends_at"] == first_end + 30 * clock.DAY


def test_未到期续费从原到期日顺延(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    first_end = run(entitlements.get(db, entitlement_id))["ends_at"]
    clock.advance(5 * clock.DAY)
    buy(db, buyer, "plus-5-30d")
    assert run(entitlements.get(db, entitlement_id))["ends_at"] == first_end + 30 * clock.DAY


def test_已到期续费从付款时刻起算(db, buyer):
    """保留期不吞新购买时长（PRICING.md「已到期从新付款时间重新起算」）。"""
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    clock.advance(40 * clock.DAY)
    run(entitlements.settle_expiries(db, now=clock.now()))
    buy(db, buyer, "plus-5-30d")
    entitlement = run(entitlements.get(db, entitlement_id))
    assert entitlement["ends_at"] == clock.now() + 30 * clock.DAY


def test_保留期内续费也从付款时刻起算(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    clock.advance(34 * clock.DAY)                     # 33 天到期，保留到 36 天
    run(entitlements.settle_expiries(db, now=clock.now()))
    assert run(seats.current(db, entitlement_id))["state"] == "retained"
    buy(db, buyer, "plus-5-30d")
    entitlement = run(entitlements.get(db, entitlement_id))
    assert entitlement["ends_at"] == clock.now() + 30 * clock.DAY
    assert run(seats.current(db, entitlement_id))["state"] == "active"   # 坐回原来的号


def test_到期转入保留期_保留结束释放席位(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    clock.advance(33 * clock.DAY)
    report = run(entitlements.settle_expiries(db, now=clock.now()))
    assert report.expired == (entitlement_id,)
    assert run(entitlements.get(db, entitlement_id))["state"] == "expired"
    assert run(seats.current(db, entitlement_id))["state"] == "retained"
    assert run(seats.occupied(db, ACCOUNT)) == 0

    clock.advance(3 * clock.DAY)
    report = run(entitlements.settle_expiries(db, now=clock.now()))
    assert report.released == (entitlement_id,)
    assert run(seats.current(db, entitlement_id)) is None
    seat = run(seats.history(db, entitlement_id))[0]
    assert seat["state"] == "released" and seat["released_at"] == clock.now()


# ---------- 升级（方案 5.4） ----------

def test_升级差价按33天算得136元(db, buyer):
    """方案 5.4 的原例：Plus 5 人车 30 天加赠 3 天，刚买完就升级。"""
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    assert run(entitlements.quote_upgrade(db, entitlement_id, now=clock.now())) == 13600


def test_升级差价按小时精确算(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    clock.advance(12 * 3600)                       # 剩 32.5 天
    # 123 元 ÷ 30 × 32.5 = 133.25 → 向上取整 134 元
    assert run(entitlements.quote_upgrade(db, entitlement_id, now=clock.now())) == 13400


def test_升级订单只改车型_时间与席位不变(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-3-30d")
    before = run(entitlements.get(db, entitlement_id))
    seat_before = run(seats.current(db, entitlement_id))
    clock.advance(3600)

    order_id, diff = upgrade(db, buyer, entitlement_id)
    # (154−51) ÷ 30 × 32.958… 天 ≈ 113.16 元 → 向上取整 114 元
    assert diff == 11400
    after = run(entitlements.get(db, entitlement_id))
    assert after["vehicle"] == 1
    assert after["ends_at"] == before["ends_at"]                 # 升级不动时间
    assert after["retained_until"] == before["retained_until"]
    assert after["home_account_id"] == before["home_account_id"]
    assert run(seats.current(db, entitlement_id))["id"] == seat_before["id"]   # 人没挪窝
    assert run(orders.get(db, order_id))["entitlement_id"] == entitlement_id


def test_升级订单的金额是差价不是全价(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    order_id, diff = upgrade(db, buyer, entitlement_id)
    order = run(orders.get(db, order_id))
    assert diff == 13600 and order["amount_minor"] == 13600
    assert order["amount_minor"] < offers.price_30d("plus", 1)   # 不是 ¥154 的全价
    assert order["offer_id"] == "plus-1-30d"                     # 指向升级到的目标商品


def test_升级后单独买独享不会并进同一张月票(db, buyer_with_two_cars):
    """方案 2.4 情况二：车上还有别人时新买一份，两份权益各算各的。"""
    user = buyer_with_two_cars
    shared, _ = buy(db, user, "plus-5-30d")
    solo, _ = buy(db, user, "plus-1-30d")
    assert shared != solo
    assert run(entitlements.get(db, shared))["vehicle"] == 5
    assert run(entitlements.get(db, solo))["vehicle"] == 1


def test_车上有别人时不能就地升级(db, buyer):
    """方案 2.4 情况二：号上还有别的付费席位，得另买一份独享。"""
    make_user(db, "u_test00000000000002")
    shared, _ = buy(db, buyer, "plus-5-30d")
    with db.write() as conn:
        conn.execute("INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle,"
                     " starts_at, ends_at, retained_until, home_account_id, state, created_at)"
                     " VALUES ('e_other','u_test00000000000002','plus',5,?,?,?,?,'active',?)",
                     (clock.now(), clock.now() + clock.DAY, 0, ACCOUNT, clock.now()))
        seats.bind_on(conn, "e_other", ACCOUNT, reason="assign", now=clock.now())
    with pytest.raises(Conflict, match="还有别人"):
        run(orders.create_upgrade(db, user_id=buyer, entitlement_id=shared, now=clock.now()))


def test_已到期的权益不能升级(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")
    clock.advance(40 * clock.DAY)
    run(entitlements.settle_expiries(db, now=clock.now()))
    with pytest.raises(Conflict, match="不能升级"):
        run(orders.create_upgrade(db, user_id=buyer, entitlement_id=entitlement_id,
                                  now=clock.now()))


def test_独享不能再升级(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-1-30d")
    with pytest.raises(Conflict, match="不是拼车"):
        run(orders.create_upgrade(db, user_id=buyer, entitlement_id=entitlement_id,
                                  now=clock.now()))


# ---------- 退款回收 ----------

def test_退款首购_月票作废_席位释放(db, buyer):
    entitlement_id, order_id = buy(db, buyer, "plus-5-30d")
    result = refund(db, order_id)

    assert result.entitlement_state == "revoked"
    entitlement = run(entitlements.get(db, entitlement_id))
    assert entitlement["state"] == "revoked" and entitlement["ends_at"] == 0
    assert run(seats.current(db, entitlement_id)) is None
    assert run(seats.occupied(db, ACCOUNT)) == 0


def test_退款续费_时间按剩下的订单重算(db, buyer):
    """不是减去一个数，是把这张月票从剩下的订单重新算一遍。"""
    entitlement_id, first = buy(db, buyer, "plus-5-30d")     # 33 天
    original_end = run(entitlements.get(db, entitlement_id))["ends_at"]

    clock.advance(clock.DAY)
    _, renewal = buy(db, buyer, "plus-5-30d")                # 再 +30 天
    assert run(entitlements.get(db, entitlement_id))["ends_at"] == original_end + 30 * clock.DAY

    result = refund(db, renewal)
    assert result.entitlement_state == "active"              # 首购那笔还在，月票还活着
    assert run(entitlements.get(db, entitlement_id))["ends_at"] == original_end


def test_退款续费_扣回后已到期就释放席位(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")         # 33 天
    clock.advance(34 * clock.DAY)                            # 已过期，在保留期内
    _, renewal = buy(db, buyer, "plus-5-30d")                # 从付款时刻起算 +30 天
    assert run(entitlements.get(db, entitlement_id))["state"] == "active"

    result = refund(db, renewal)
    assert result.entitlement_state == "expired"
    entitlement = run(entitlements.get(db, entitlement_id))
    assert entitlement["state"] == "expired" and entitlement["ends_at"] < clock.now()
    assert run(seats.current(db, entitlement_id)) is None
    assert run(seats.occupied(db, ACCOUNT)) == 0


def test_退款升级_车型改回去(db, buyer):
    entitlement_id, _ = buy(db, buyer, "plus-3-30d")
    before = run(entitlements.get(db, entitlement_id))
    order_id, _ = upgrade(db, buyer, entitlement_id)
    assert run(entitlements.get(db, entitlement_id))["vehicle"] == 1

    result = refund(db, order_id)
    after = run(entitlements.get(db, entitlement_id))
    assert result.entitlement_state == "active"
    assert after["vehicle"] == 3                             # 改回原来的车型
    assert after["ends_at"] == before["ends_at"]             # 时间不受升级退款影响


def test_退款后逐笔解释仍对得上(db, buyer):
    entitlement_id, first = buy(db, buyer, "plus-5-30d")
    clock.advance(clock.DAY)
    _, renewal = buy(db, buyer, "plus-5-30d")
    refund(db, renewal)

    steps = run(entitlements.timeline(db, entitlement_id))
    assert [step.kind for step in steps] == ["order", "order"]
    assert "已退款，不计入" in steps[1].detail
    assert steps[-1].ends_at == run(entitlements.get(db, entitlement_id))["ends_at"]


def test_没有权益的订单退款是空操作(db, buyer):
    """待支付/已关单的订单没有开通过，退不到任何权益上。"""
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    with db.write() as conn:
        conn.execute("UPDATE orders SET status='paid', paid_at=? WHERE order_id=?",
                     (clock.now(), order_id))
    run(orders.mark_refunding(db, order_id, now=clock.now()))
    assert run(orders.mark_refunded(db, order_id, now=clock.now())).entitlement_state == ""


# ---------- 逐笔解释 ----------

def test_逐笔解释能对上到期时间(db, buyer):
    """每一笔变化都摊得开，重算出来的到期时间与库里的一致。"""
    entitlement_id, _ = buy(db, buyer, "plus-5-30d")            # +33 天（含首购加赠）
    clock.advance(clock.DAY)
    buy(db, buyer, "plus-5-30d")                                # +30 天
    run(entitlements.grant_manual(db, user_id=buyer, tier="plus", vehicle=5,
                                  seconds=2 * clock.DAY, now=clock.now(), detail="fault:1"))
    upgrade(db, buyer, entitlement_id)                          # 改车型，不动时间

    steps = run(entitlements.timeline(db, entitlement_id))
    assert [step.kind for step in steps] == ["order", "order", "compensation", "upgrade"]
    assert steps[0].detail.endswith("首购加赠 3 天")
    assert steps[1].delta_seconds == 30 * clock.DAY
    assert steps[2].delta_seconds == 2 * clock.DAY
    assert steps[3].delta_seconds == 0
    assert steps[-1].ends_at == run(entitlements.get(db, entitlement_id))["ends_at"]


def test_同档同车型才续费到同一张月票(db, buyer_with_two_cars):
    user = buyer_with_two_cars
    shared, _ = buy(db, user, "plus-5-30d")
    same, _ = buy(db, user, "plus-5-30d")
    three, _ = buy(db, user, "plus-3-30d")
    assert same == shared
    assert three != shared
