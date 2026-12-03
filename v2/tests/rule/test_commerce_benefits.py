"""福利（方案 5.5、5.6）：签到、活动码、邀请。"""
import asyncio

import pytest

from chatshare import clock
from chatshare.commerce import benefits, credits, entitlements
from chatshare.errors import Conflict, NotFound

INVITER = "u_inviter000000000001"
INVITEE = "u_invitee000000000001"


def run(coro):
    return asyncio.run(coro)


def make_user(db, user_id):
    with db.write() as conn:
        conn.execute("INSERT INTO users(user_id, email, password_hash, created_at)"
                     " VALUES (?,?,?,?)", (user_id, f"{user_id}@example.com", "x", clock.now()))
    return user_id


@pytest.fixture
def user(db):
    return make_user(db, INVITEE)


# ---------- 签到 ----------

def test_首次签到开14天窗口并加3次(db, user):
    result = run(benefits.checkin(db, user, now=clock.now()))
    assert result.granted == 3 and result.count == 1 and result.already is False
    assert result.window_ends_at == clock.now() + 14 * clock.DAY
    assert run(credits.balance(db, user, now=clock.now())) == 3
    with db.read() as conn:
        entry = conn.execute("SELECT * FROM credit_entries WHERE source='checkin'").fetchone()
    assert entry["expires_at"] == clock.now() + 30 * clock.DAY


def test_同一天重复点不发第二次奖(db, user):
    run(benefits.checkin(db, user, now=clock.now()))
    again = run(benefits.checkin(db, user, now=clock.now()))
    assert again.already is True and again.granted == 0 and again.count == 1
    assert run(credits.balance(db, user, now=clock.now())) == 3


def test_北京时间跨日可以再签(db, user):
    run(benefits.checkin(db, user, now=clock.now()))
    assert benefits.beijing_day(clock.now()) == "2026-09-21"
    clock.advance(2 * 3600)                     # 跨到北京时间 09-22
    assert benefits.beijing_day(clock.now()) == "2026-09-22"
    result = run(benefits.checkin(db, user, now=clock.now()))
    assert result.granted == 3 and result.count == 2


def test_累计7次封顶(db, user):
    for _ in range(7):
        run(benefits.checkin(db, user, now=clock.now()))
        clock.advance(clock.DAY)
    with pytest.raises(Conflict, match="本轮签到已完成"):
        run(benefits.checkin(db, user, now=clock.now()))
    assert run(credits.balance(db, user, now=clock.now())) == 21


def test_14天窗口结束后可以开新一轮(db, user):
    run(benefits.checkin(db, user, now=clock.now()))
    clock.advance(14 * clock.DAY + 1)
    result = run(benefits.checkin(db, user, now=clock.now()))
    assert result.count == 1 and result.granted == 3
    assert result.window_ends_at == clock.now() + 14 * clock.DAY


def test_签到进度可查且不写入(db, user):
    state = run(benefits.checkin_state(db, user, now=clock.now()))
    assert state.count == 0 and state.already is False
    run(benefits.checkin(db, user, now=clock.now()))
    state = run(benefits.checkin_state(db, user, now=clock.now()))
    assert state.count == 1 and state.already is True


# ---------- 活动码 ----------

def test_活动码加20次一码一人一次(db, user):
    run(benefits.create_code(db, "QQ-GROUP", channel="qq", now=clock.now()))
    first = run(benefits.redeem(db, user, "QQ-GROUP", now=clock.now()))
    assert first.granted == 20 and first.already is False
    assert first.channel == "qq"

    again = run(benefits.redeem(db, user, "QQ-GROUP", now=clock.now()))
    assert again.already is True and again.granted == 0
    assert run(credits.balance(db, user, now=clock.now())) == 20


def test_无效活动码明确报错(db, user):
    with pytest.raises(NotFound):
        run(benefits.redeem(db, user, "NOPE", now=clock.now()))


def test_停用的活动码不能兑换(db, user):
    run(benefits.create_code(db, "QQ-GROUP", channel="qq", now=clock.now()))
    with db.write() as conn:
        conn.execute("UPDATE promo_codes SET active=0 WHERE code='QQ-GROUP'")
    with pytest.raises(NotFound):
        run(benefits.redeem(db, user, "QQ-GROUP", now=clock.now()))


def test_按渠道统计领取与付费(db, user):
    from chatshare.commerce import offers
    run(offers.sync(db))
    other = make_user(db, "u_other00000000000001")
    run(benefits.create_code(db, "QQ-GROUP", channel="qq", now=clock.now()))
    run(benefits.create_code(db, "WX-GROUP", channel="wechat", now=clock.now()))
    run(benefits.redeem(db, user, "QQ-GROUP", now=clock.now()))
    run(benefits.redeem(db, other, "QQ-GROUP", now=clock.now()))
    run(benefits.redeem(db, other, "WX-GROUP", now=clock.now()))

    with db.write() as conn:
        conn.execute("INSERT INTO orders(order_id, user_id, offer_id, tier, vehicle, days,"
                     " amount_minor, status, created_at, paid_at) VALUES"
                     " ('o_paid',?, 'plus-5-30d','plus',5,30,3100,'paid',?,?)",
                     (other, clock.now(), clock.now()))

    stats = {row["channel"]: row for row in run(benefits.channel_stats(db))}
    assert stats["qq"]["redeemed"] == 2 and stats["qq"]["paid"] == 1
    assert stats["wechat"]["redeemed"] == 1 and stats["wechat"]["paid"] == 1


# ---------- 邀请 ----------

def test_被邀请人首次对话后加10次(db, user):
    inviter = make_user(db, INVITER)
    run(benefits.bind(db, inviter, user, now=clock.now()))
    assert run(benefits.referral_of(db, user))["state"] == "pending"

    assert run(benefits.activate(db, user, now=clock.now())) == "activated"
    assert run(credits.balance(db, user, now=clock.now())) == 10
    assert run(benefits.activate(db, user, now=clock.now())) == "activated"   # 不重复发
    assert run(credits.balance(db, user, now=clock.now())) == 10


def test_被邀请人首次付费后邀请人得3天Plus(db, user):
    inviter = make_user(db, INVITER)
    run(benefits.bind(db, inviter, user, now=clock.now()))
    run(benefits.activate(db, user, now=clock.now()))

    with db.write() as conn:
        assert benefits.reward_on_payment_on(conn, user, now=clock.now()) == "rewarded"
    assert run(benefits.referral_of(db, user))["state"] == "rewarded"

    active = run(entitlements.active(db, inviter, now=clock.now()))
    assert len(active) == 1
    assert active[0]["tier"] == "plus"
    assert active[0]["ends_at"] == clock.now() + 3 * clock.DAY
    with db.read() as conn:
        comp = conn.execute("SELECT * FROM compensations WHERE entitlement_id=?",
                            (active[0]["entitlement_id"],)).fetchone()
    assert comp["detail"] == f"referral:{user}" and comp["seconds"] == 3 * clock.DAY


def test_同设备自邀不发奖(db, user):
    inviter = make_user(db, INVITER)
    run(benefits.record_signal(db, inviter, "device", "same-device-digest", now=clock.now()))
    run(benefits.record_signal(db, user, "device", "same-device-digest", now=clock.now()))
    run(benefits.bind(db, inviter, user, now=clock.now()))

    assert run(benefits.activate(db, user, now=clock.now())) == "rejected"
    assert run(credits.balance(db, user, now=clock.now())) == 0
    with db.write() as conn:
        assert benefits.reward_on_payment_on(conn, user, now=clock.now()) == "rejected"
    assert run(entitlements.active(db, inviter, now=clock.now())) == []


def test_同支付账号自邀不发奖(db, user):
    inviter = make_user(db, INVITER)
    run(benefits.record_signal(db, inviter, "payment_account", "same-card", now=clock.now()))
    run(benefits.record_signal(db, user, "payment_account", "same-card", now=clock.now()))
    run(benefits.bind(db, inviter, user, now=clock.now()))
    assert run(benefits.activate(db, user, now=clock.now())) == "rejected"


def test_同IP只标记不拦奖(db, user):
    """群里共用一个出口的人很多，同 IP 不足以判定自邀。"""
    inviter = make_user(db, INVITER)
    run(benefits.record_signal(db, inviter, "ip", "same-ip", now=clock.now()))
    run(benefits.record_signal(db, user, "ip", "same-ip", now=clock.now()))
    run(benefits.bind(db, inviter, user, now=clock.now()))

    assert run(benefits.activate(db, user, now=clock.now())) == "activated"
    assert run(credits.balance(db, user, now=clock.now())) == 10
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM referral_signals WHERE kind='ip'"
                            ).fetchone()[0] == 2


def test_一个被邀请人只归一个邀请人(db, user):
    first = make_user(db, INVITER)
    second = make_user(db, "u_inviter000000000002")
    run(benefits.bind(db, first, user, now=clock.now()))
    run(benefits.bind(db, first, user, now=clock.now()))          # 同一个邀请人，幂等
    with pytest.raises(Conflict, match="已经绑定过"):
        run(benefits.bind(db, second, user, now=clock.now()))


def test_没有邀请人时激活是空操作(db, user):
    assert run(benefits.activate(db, user, now=clock.now())) is None
    assert run(credits.balance(db, user, now=clock.now())) == 0


def test_不能邀请自己(db, user):
    with pytest.raises(Conflict, match="自己"):
        run(benefits.bind(db, user, user, now=clock.now()))


def test_付款开通时一并发出邀请人奖励(db, user, seed):
    """「好友首次付费」是付款开通的一部分，不能等后台任务补。"""
    from chatshare.commerce import offers, orders, payments
    run(offers.sync(db))
    seed("a_test0000000000000001")
    inviter = make_user(db, INVITER)
    run(benefits.bind(db, inviter, user, now=clock.now()))
    run(benefits.activate(db, user, now=clock.now()))

    order_id = run(orders.create(db, user_id=user, offer_id="plus-5-30d", now=clock.now()))
    order = run(orders.get(db, order_id))
    callback = payments.Callback(order_id=order_id, provider_txn="T-1",
                                 amount_minor=int(order["amount_minor"]), paid_at=clock.now(),
                                 method="alipay", raw_digest="d")
    run(orders.pay(db, callback, now=clock.now()))

    assert run(benefits.referral_of(db, user))["state"] == "rewarded"
    active = run(entitlements.active(db, inviter, now=clock.now()))
    assert active[0]["ends_at"] == clock.now() + 3 * clock.DAY
    assert run(credits.balance(db, user, now=clock.now())) == 10   # 被邀请人那 10 次不受影响
