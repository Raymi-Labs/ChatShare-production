"""订单的一生（方案 5.2）：下单占位、付款开通、超时关单、迟到付款、退款。

选号走真号池（`pool.allocate.pick_paid`），所以这些用例也守着
「售罄不能下单」这条线——占位、容量、售罄三件事只有一个家。
"""
import asyncio

import pytest

from chatshare import clock
from chatshare.commerce import entitlements, offers, orders, payments, seats
from chatshare.errors import Conflict, NoCapacity, NotFound, PaymentRejected

ACCOUNT = "a_test0000000000000001"


def run(coro):
    return asyncio.run(coro)


def make_user(db, user_id="u_test00000000000001"):
    with db.write() as conn:
        conn.execute("INSERT INTO users(user_id, email, password_hash, created_at)"
                     " VALUES (?,?,?,?)", (user_id, f"{user_id}@example.com", "x", clock.now()))
    return user_id


def fill_car(db, account_id, taken, *, vehicle=5, tier="plus"):
    """把车坐满：taken 个付费席位。用来验「售罄不能付款」。"""
    for index in range(taken):
        user_id, entitlement_id = f"u_filler{index:018d}", f"e_fill{index:018d}"
        make_user(db, user_id)
        with db.write() as conn:
            conn.execute(
                "INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at,"
                " ends_at, retained_until, home_account_id, state, created_at)"
                " VALUES (?,?,?,?,?,?,0,?,'active',?)",
                (entitlement_id, user_id, tier, vehicle, clock.now(),
                 clock.now() + clock.DAY, account_id, clock.now()))
            conn.execute(
                "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
                " VALUES (?,?,'active','assign',?)", (entitlement_id, account_id, clock.now()))


def callback(order_id, amount_minor, txn="T-1", paid_at=None):
    return payments.Callback(order_id=order_id, provider_txn=txn, amount_minor=amount_minor,
                             paid_at=clock.now() if paid_at is None else paid_at,
                             method="alipay", raw_digest="digest")


@pytest.fixture
def buyer(db, seed):
    run(offers.sync(db))
    seed(ACCOUNT)
    return make_user(db)


def test_下单写快照并占位(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    order = run(orders.get(db, order_id))
    assert order["status"] == "pending"
    assert order["tier"] == "plus" and order["vehicle"] == 5 and order["days"] == 30
    assert order["amount_minor"] == 3100     # 快照：改价不影响已有订单
    assert order["hold_account_id"] == ACCOUNT
    assert order["paid_at"] is None
    assert order["kind"] == "purchase"
    assert order["entitlement_id"] is None   # 月票要等付款才建，付款时回填


def test_售罄不许下单(db, buyer):
    """Q44：5 人车坐满了就不能再卖第 6 张，更不能收钱。"""
    fill_car(db, ACCOUNT, 5)
    with pytest.raises(NoCapacity):
        run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    assert run(orders.for_user(db, buyer)) == []


def test_没有号也不许下单(db):
    run(offers.sync(db))
    user = make_user(db)
    with pytest.raises(NoCapacity):
        run(orders.create(db, user_id=user, offer_id="plus-5-30d", now=clock.now()))


def test_下架商品不能下单(db, buyer):
    with db.write() as conn:
        conn.execute("UPDATE offers SET listed=0 WHERE offer_id='plus-5-30d'")
    with pytest.raises(NotFound):
        run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))


def test_付款即开通_三件事在同一个事务(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    result = run(orders.pay(db, callback(order_id, 3100), now=clock.now()))

    assert result.outcome == "paid" and result.fulfilled
    order = run(orders.get(db, order_id))
    assert order["status"] == "paid" and order["paid_at"] == clock.now()
    assert order["entitlement_id"] == result.entitlement_id     # 回填
    assert order["kind"] == "purchase"
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payment_receipts WHERE order_id=?",
                            (order_id,)).fetchone()[0] == 1
        seat = conn.execute("SELECT * FROM seats WHERE entitlement_id=?",
                            (result.entitlement_id,)).fetchone()
    assert seat["account_id"] == ACCOUNT and seat["state"] == "active"
    assert seat["reason"] == "assign"


def test_重复通知只开通一次(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    first = run(orders.pay(db, callback(order_id, 3100), now=clock.now()))
    clock.advance(3600)
    replay = run(orders.pay(db, callback(order_id, 3100), now=clock.now()))

    assert replay.outcome == "replayed"
    assert replay.entitlement_id is None
    entitlement = run(entitlements.get(db, first.entitlement_id))
    assert entitlement["ends_at"] == clock.now() - 3600 + 33 * clock.DAY   # 没有多给一小时
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payment_receipts WHERE order_id=?",
                            (order_id,)).fetchone()[0] == 1


def test_金额不符拒收(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    with pytest.raises(PaymentRejected, match="金额不符"):
        run(orders.pay(db, callback(order_id, 1), now=clock.now()))
    assert run(orders.get(db, order_id))["status"] == "pending"


def test_同一渠道流水只落一次(db, buyer):
    """跨订单复用流水必须被拒——否则一笔钱能开两次权益。"""
    first = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    second = run(orders.create(db, user_id=buyer, offer_id="plus-3-7d", now=clock.now()))
    run(orders.pay(db, callback(first, 3100, txn="T-9"), now=clock.now()))
    with pytest.raises(PaymentRejected, match="已经落过账"):
        run(orders.pay(db, callback(second, 2100, txn="T-9"), now=clock.now()))
    assert run(orders.get(db, second))["status"] == "pending"
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM orders WHERE provider_txn='T-9'"
                            ).fetchone()[0] == 1


def test_十五分钟自动关单(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    clock.advance(899)
    assert run(orders.close_expired(db, now=clock.now())) == []
    assert run(orders.get(db, order_id))["status"] == "pending"

    clock.advance(1)
    assert run(orders.close_expired(db, now=clock.now())) == [order_id]
    order = run(orders.get(db, order_id))
    assert order["status"] == "closed" and order["closed_at"] == clock.now()


def test_关单后付款_有空位则重新开通(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    clock.advance(901)
    run(orders.close_expired(db, now=clock.now()))
    assert run(orders.get(db, order_id))["status"] == "closed"

    result = run(orders.pay(db, callback(order_id, 3100), now=clock.now()))
    assert result.outcome == "paid"
    order = run(orders.get(db, order_id))
    assert order["status"] == "paid" and order["closed_at"] is None
    assert run(orders.manual_queue(db)) == []


def test_关单后付款_没空位则转人工(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    clock.advance(901)
    run(orders.close_expired(db, now=clock.now()))
    fill_car(db, ACCOUNT, 5)                      # 关单之后车被别人坐满了

    result = run(orders.pay(db, callback(order_id, 3100), now=clock.now()))
    assert result.outcome == "manual"
    assert run(orders.get(db, order_id))["status"] == "closed"
    queue = run(orders.manual_queue(db))
    assert [row["subject"] for row in queue] == [order_id]
    assert "没有空位" in queue[0]["detail"]


def test_已付款订单再收到另一笔流水转人工(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    run(orders.pay(db, callback(order_id, 3100, txn="T-1"), now=clock.now()))
    result = run(orders.pay(db, callback(order_id, 3100, txn="T-2"), now=clock.now()))
    assert result.outcome == "manual"
    assert run(orders.get(db, order_id))["provider_txn"] == "T-1"
    assert "重复付款" in run(orders.manual_queue(db))[0]["detail"]


def test_退款状态机(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    with pytest.raises(Conflict):
        run(orders.mark_refunding(db, order_id, now=clock.now()))   # 还没付款

    run(orders.pay(db, callback(order_id, 3100), now=clock.now()))
    run(orders.mark_refunding(db, order_id, now=clock.now()))
    assert run(orders.get(db, order_id))["status"] == "refunding"

    run(orders.mark_refund_failed(db, order_id, now=clock.now()))
    assert run(orders.get(db, order_id))["status"] == "paid"        # 钱没退回去

    run(orders.mark_refunding(db, order_id, now=clock.now()))
    refund = run(orders.mark_refunded(db, order_id, now=clock.now()))
    order = run(orders.get(db, order_id))
    assert order["status"] == "refunded" and order["closed_at"] == clock.now()
    assert refund.entitlement_state == "revoked"


def test_已退款订单又收到付款转人工(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    run(orders.pay(db, callback(order_id, 3100), now=clock.now()))
    run(orders.mark_refunding(db, order_id, now=clock.now()))
    run(orders.mark_refunded(db, order_id, now=clock.now()))
    result = run(orders.pay(db, callback(order_id, 3100, txn="T-3"), now=clock.now()))
    assert result.outcome == "manual"
    assert "已退款" in run(orders.manual_queue(db))[0]["detail"]


def test_待支付订单的关闭时刻(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    assert run(orders.closes_at(db, order_id)) == clock.now() + 900


def test_付款后席位与权益一起落地(db, buyer):
    order_id = run(orders.create(db, user_id=buyer, offer_id="plus-1-30d", now=clock.now()))
    result = run(orders.pay(db, callback(order_id, 15400), now=clock.now()))
    assert run(seats.occupied(db, ACCOUNT)) == 1
    entitlement = run(entitlements.get(db, result.entitlement_id))
    assert entitlement["vehicle"] == 1 and entitlement["source_order_id"] == order_id


def test_续费订单占原来那个座不另找号(db, buyer, seed):
    """续费是同一张月票往后接，不该再占一个新车位。"""
    second_account = seed("a_test0000000000000002")
    first = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    result = run(orders.pay(db, callback(first, 3100), now=clock.now()))

    clock.advance(clock.DAY)
    renewal = run(orders.create(db, user_id=buyer, offer_id="plus-5-30d", now=clock.now()))
    order = run(orders.get(db, renewal))
    assert order["kind"] == "renewal"
    assert order["entitlement_id"] == result.entitlement_id
    assert order["hold_account_id"] == ACCOUNT          # 还是原来那个号
    assert second_account not in (order["hold_account_id"],)

    run(orders.pay(db, callback(renewal, 3100, txn="T-2"), now=clock.now()))
    assert run(seats.occupied(db, ACCOUNT)) == 1        # 没有多占一个座
