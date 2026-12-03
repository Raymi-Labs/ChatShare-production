"""补时（方案 5.3）：每次一行，永久保留。"""
import asyncio

import pytest

from chatshare import clock
from chatshare.commerce import compensate, entitlements, offers, orders, payments
from chatshare.errors import NotFound


def run(coro):
    return asyncio.run(coro)


def make_user(db, user_id="u_test00000000000001"):
    with db.write() as conn:
        conn.execute("INSERT INTO users(user_id, email, password_hash, created_at)"
                     " VALUES (?,?,?,?)", (user_id, f"{user_id}@example.com", "x", clock.now()))
    return user_id


@pytest.fixture
def entitlement_id(db, seed):
    run(offers.sync(db))
    seed("a_test0000000000000001")
    user = make_user(db)
    order_id = run(orders.create(db, user_id=user, offer_id="plus-5-30d", now=clock.now()))
    order = run(orders.get(db, order_id))
    callback = payments.Callback(order_id=order_id, provider_txn="T-1",
                                 amount_minor=int(order["amount_minor"]), paid_at=clock.now(),
                                 method="alipay", raw_digest="d")
    return run(orders.pay(db, callback, now=clock.now())).entitlement_id


def test_补时推后到期时间并留一行(db, entitlement_id):
    before = run(entitlements.get(db, entitlement_id))["ends_at"]
    run(compensate.compensate(db, entitlement_id, 2 * 3600, reason="fault",
                              detail="上游限流 2 小时", now=clock.now()))
    after = run(entitlements.get(db, entitlement_id))
    assert after["ends_at"] == before + 2 * 3600

    history = run(compensate.history(db, entitlement_id))
    assert len(history) == 1
    assert history[0]["seconds"] == 7200
    assert history[0]["reason"] == "fault"
    assert history[0]["detail"] == "上游限流 2 小时"


def test_补时后保留期跟着走(db, entitlement_id):
    ends = run(entitlements.get(db, entitlement_id))["ends_at"]
    run(compensate.compensate(db, entitlement_id, 86400, reason="site_incident",
                              now=clock.now()))
    assert run(entitlements.get(db, entitlement_id))["retained_until"] == ends + 86400 + 3 * 86400


def test_多次补时各留一行(db, entitlement_id):
    for seconds in (3600, 7200, 10800):
        run(compensate.compensate(db, entitlement_id, seconds, reason="manual",
                                  detail=f"+{seconds}", now=clock.now()))
    history = run(compensate.history(db, entitlement_id))
    assert [row["seconds"] for row in history] == [3600, 7200, 10800]
    assert [row["id"] for row in history] == sorted(row["id"] for row in history)


def test_补时原因必须在名单里(db, entitlement_id):
    with pytest.raises(ValueError, match="原因"):
        run(compensate.compensate(db, entitlement_id, 60, reason="whatever", now=clock.now()))


def test_不存在的权益补不了时(db):
    with pytest.raises(NotFound):
        run(compensate.compensate(db, "e_missing", 60, reason="manual", now=clock.now()))


def test_补时进入逐笔解释(db, entitlement_id):
    run(compensate.compensate(db, entitlement_id, 86400, reason="upstream_outage",
                              detail="官方故障", actor="admin:1", now=clock.now()))
    steps = run(entitlements.timeline(db, entitlement_id))
    assert [step.kind for step in steps] == ["order", "compensation"]
    assert steps[-1].ends_at == run(entitlements.get(db, entitlement_id))["ends_at"]
