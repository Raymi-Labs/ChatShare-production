"""升级差价：逐格核对 PRD 04 的那张对照表。

那张表之所以好用，是因为它是**别人按同一个公式手算出来的**——我算的
和它算的不一样，就说明有一边错了，而不是「差不多」。表里的「每天差价」
是显示值（¥3.43 其实是 10300÷30 = ¥3.4333），直接拿显示值去乘会差几块钱，
所以这里既核每天差价（到分），也核最后那两个总价。
"""
from __future__ import annotations

import pytest

from carpool import (allocate, clock, entitlements, offers, orders, seats,
                     upgrade)
from carpool.errors import Denied, SoldOut
from tests.conftest import make_user
from tests.test_allocate import (USER, add_account, new_entitlement, seed_people,
                                 seat_them)

DAY = 86400

# PRD 04 R2 的对照表：原车型 -> (每天差价分, 剩余 20 天分, 剩余 10 天分)
PRD_TABLE = {
    ("plus", 5): (410, 8200, 4100),
    ("plus", 3): (10300 / 30, 6900, 3500),
    ("pro", 5): (54400 / 30, 36300, 18200),
    ("pro", 3): (45300 / 30, 30200, 15100),
}


@pytest.mark.parametrize("key", sorted(PRD_TABLE))
def test_the_prd_table_reproduces_exactly(db, key):
    tier, from_seats = key
    per_day, twenty, ten = PRD_TABLE[key]
    got_per_day = db.read_now(
        lambda c: upgrade.daily_difference_minor(c, tier, from_seats))
    assert got_per_day == pytest.approx(per_day, abs=1e-9), "每天差价"

    got_twenty = db.read_now(
        lambda c: upgrade.upgrade_fee_minor(c, tier, from_seats, 20 * DAY))
    assert got_twenty == twenty, f"{tier} {from_seats} 人车剩 20 天"

    got_ten = db.read_now(
        lambda c: upgrade.upgrade_fee_minor(c, tier, from_seats, 10 * DAY))
    assert got_ten == ten, f"{tier} {from_seats} 人车剩 10 天"


def test_the_fee_rounds_up_to_a_whole_yuan(db):
    """Plus 3 人车剩一天：343.33 分 = ¥3.4333，要收 ¥4 而不是 ¥3。
    向下取整等于我们自己在差价上少收，而这条路径上不该有折扣。"""
    one_day = db.read_now(lambda c: upgrade.upgrade_fee_minor(c, "plus", 3, DAY))
    assert one_day == 400
    # 差一点点也要进一元。
    tiny = db.read_now(lambda c: upgrade.upgrade_fee_minor(c, "plus", 3, 60))
    assert tiny == 100


def test_remaining_time_is_counted_by_the_hour(db):
    """「剩余天数按小时精确算」：20 天和 20 天零 12 小时不是同一个价。"""
    whole = db.read_now(lambda c: upgrade.upgrade_fee_minor(c, "plus", 5, 20 * DAY))
    half_more = db.read_now(
        lambda c: upgrade.upgrade_fee_minor(c, "plus", 5, 20 * DAY + DAY // 2))
    assert half_more == 8500, "20.5 天 × ¥4.10 = ¥84.05，向上取整到元是 ¥85"
    assert half_more > whole


def test_an_expired_entitlement_costs_nothing_to_upgrade(db):
    """已经到期就没有「剩余天数」可折算，补 0。调用方要先拦下来——
    PRD 要求「已到期或保留期内要先续费」，这条公式不替它做那个判断。"""
    assert db.read_now(lambda c: upgrade.upgrade_fee_minor(c, "plus", 5, 0)) == 0
    assert db.read_now(lambda c: upgrade.upgrade_fee_minor(c, "plus", 5, -DAY)) == 0


def test_a_negative_difference_never_pays_the_user_back(db):
    """价表被改乱时（原车型比独享贵）差价为负。返回 0 是「不用补」，
    不是「退钱」——退款有它自己的一条流程，不该从按天折算的公式里漏出来。"""
    db.write_now(lambda c: c.execute(
        "UPDATE offers SET price_minor=? WHERE offer_id='plus-5-30d'", (99900,)))
    assert db.read_now(lambda c: upgrade.upgrade_fee_minor(c, "plus", 5, 20 * DAY)) == 0


# ---------------------------------------------------------------- 能不能原地升


def test_upgrading_in_place_needs_the_car_to_itself(db):
    add_account(db, "acc-1")
    new_entitlement(db)
    db.write_now(lambda c: allocate.assign_on(c, "e_new", "plus", 5))
    assert db.read_now(lambda c: upgrade.can_upgrade_in_place(c, "acc-1")) is True

    seat_them(db, "acc-1", vehicle=5, seat="seat-2")
    assert db.read_now(lambda c: upgrade.can_upgrade_in_place(c, "acc-1")) is False


def test_a_retained_neighbour_blocks_the_upgrade(db):
    """保留期的人还能续费回来。把车改成独享，他回来时车已经是别人的了
    ——所以他必须算「车上还有别人」。"""
    add_account(db, "acc-1")
    new_entitlement(db)
    db.write_now(lambda c: allocate.assign_on(c, "e_new", "plus", 5))
    seat_them(db, "acc-1", vehicle=5, seat="seat-2", state="retained")
    assert db.read_now(lambda c: upgrade.can_upgrade_in_place(c, "acc-1")) is False


def test_an_empty_account_cannot_upgrade_anything(db):
    add_account(db, "acc-1")
    assert db.read_now(lambda c: upgrade.can_upgrade_in_place(c, "acc-1")) is False


# ---------------------------------------------------------------- 升级单：从下单到兑现
#
# 上面那一组测的是**价钱**。这一组测的是钱变成票的那一段：占的位子、
# 换号之后旧对话怎么办、到期时间动不动。这一段错了不会算错钱，
# 但会让用户付完钱看不到自己的历史和对话。


MONTH = offers.offer_id_of("plus", 3, offers.DEFAULT_DAYS)


def _buy(db, user_id: str, at: int, offer_id: str = MONTH):
    """正常买一张票（走真正的下单 + 付款），拿到权益和它的席位。"""
    def job(conn):
        order = orders.create_on(conn, user_id, offer_id, at)
        paid = orders.pay_on(conn, order.order_id, f"txn-{order.order_id}",
                             order.amount_minor, at)
        ent = entitlements.get_on(conn, paid.entitlement_id)
        return paid, ent, seats.seat_on(conn, ent.entitlement_id)
    return db.write_now(job)


def _upgrade(db, user_id: str, entitlement_id: str, at: int):
    """开一张升级单并付款，返回 `(付款后的订单, 付款后的权益)`。"""
    def job(conn):
        order = orders.create_upgrade_on(conn, user_id, entitlement_id, at)
        paid = orders.pay_on(conn, order.order_id, f"up-{order.order_id}",
                             order.amount_minor, at)
        return paid, entitlements.get_on(conn, entitlement_id)
    return db.write_now(job)


def test_车上只有他一个人_原地升_号不变对话不动(db):
    """原地升的判据是「车上没有别人」，兑现的动作是**把这个号标成他的独享**。
    到期时间一个字不动——升级换的是车型，不是时长。"""
    seed_people(db)
    add_account(db, "acc-1")
    user = USER
    _, before, seat = _buy(db, user, DAY)
    assert seat.account_id == "acc-1"

    order, after = _upgrade(db, user, before.entitlement_id, DAY + 3600)

    assert after.seats == 1
    assert after.ends_at == before.ends_at, "升级不改到期时间"
    assert order.days == 0, "升级单的天数是 0，重算才不会给它加天数"
    assert order.upgraded_from == 3, "订单上要留着「从几人车升上来」"

    where = db.read_now(lambda c: seats.seat_on(c, before.entitlement_id))
    assert where.account_id == "acc-1", "原地升不上新号"
    assert where.seat == seat.seat, "原地升连位子号都不变"
    assert db.read_now(lambda c: c.execute(
        "SELECT exclusive_user FROM accounts WHERE account_id='acc-1'"
    ).fetchone()["exclusive_user"]) == user, "这个号从此只归他"


def test_车上还有别人_升独享换到一个空号上_旧对话变只读(db):
    """车上还有别人时不能把车改成独享——那等于改掉同车其他人买到的东西。
    所以换到一个空号上：新号是独享，旧号上他的对话留在原地、变成只读。"""
    seed_people(db)
    other = make_user(db, "other@example.com")
    add_account(db, "acc-1", created_at=DAY)
    add_account(db, "acc-2", created_at=DAY + 1)
    _, mine, seat = _buy(db, USER, DAY)
    _buy(db, other, DAY)                       # 第二个人上同一辆车
    assert db.read_now(lambda c: allocate.occupants_on(c, "acc-1")) == 2

    # 他在旧号上有一段对话。换号之后它必须变成只读，而不是跟着人走——
    # 对话是上游的东西，搬不动，只能让人看见「旧的还在，只是不能接着写」。
    db.write_now(lambda c: c.execute(
        """INSERT INTO conversations(conv_id, user_id, account_id, seat, title,
                                     mode, created_at, last_seen_at)
           VALUES ('c-1', ?, 'acc-1', ?, '旧对话', 'writable', ?, ?)""",
        (USER, seat.seat, DAY, DAY)))

    pending = db.write_now(lambda c: orders.create_upgrade_on(
        c, USER, mine.entitlement_id, DAY + 3600))
    assert pending.hold_account_id == "acc-2", "空号给升级单占住了"
    assert pending.hold_seat == "seat-1"

    order = db.write_now(lambda c: orders.pay_on(
        c, pending.order_id, f"up-{pending.order_id}", pending.amount_minor,
        DAY + 3600))
    after = db.read_now(lambda c: entitlements.get_on(c, mine.entitlement_id))

    assert after.seats == 1
    assert after.ends_at == mine.ends_at
    old = db.read_now(lambda c: seats.seat_on(c, mine.entitlement_id))
    assert old.account_id == "acc-2" and old.seat == "seat-1"
    assert db.read_now(lambda c: c.execute(
        "SELECT exclusive_user FROM accounts WHERE account_id='acc-2'"
    ).fetchone()["exclusive_user"]) == USER
    assert db.read_now(lambda c: c.execute(
        "SELECT mode FROM conversations WHERE conv_id='c-1'"
    ).fetchone()["mode"]) == "readonly"
    # 旧座的绑定的确放掉了：他在旧号上只剩一个**别人的**位子。
    # 不放的话他一个人占着两个位子，而另一个位子卖不出去。
    assert db.read_now(lambda c: allocate.occupants_on(c, "acc-1")) == 1
    # 占位已经兑现，不能再挂着——否则它会被当成「还有一笔待支付占着座」。
    assert order.hold_seat == "" and order.hold_account_id == ""


def test_升级的价钱就是差价(db):
    seed_people(db)
    add_account(db, "acc-1")
    _, ent, _ = _buy(db, USER, DAY)
    at = DAY + 3600
    expected = db.read_now(lambda c: upgrade.upgrade_fee_minor(
        c, ent.tier, ent.seats, ent.ends_at - at))
    order = db.write_now(lambda c: orders.create_upgrade_on(
        c, USER, ent.entitlement_id, at))
    assert order.amount_minor == expected
    assert order.tier == ent.tier
    assert order.seats == 1


def test_升级单占住的空号不会被别人买走(db):
    """升级单在**下单时**就占住那个空号——因为「车上还有别人」时他必须换个号，
    而那个号要是被别人买走，他付完钱就没地方去了。"""
    seed_people(db)
    other = make_user(db, "other@example.com")
    add_account(db, "acc-1", created_at=DAY)
    add_account(db, "acc-2", created_at=DAY + 1)
    _, mine, _ = _buy(db, USER, DAY)
    _buy(db, other, DAY)

    db.write_now(lambda c: orders.create_upgrade_on(c, USER, mine.entitlement_id,
                                                    DAY + 60))
    excl = offers.offer_id_of("plus", 1, offers.DEFAULT_DAYS)
    assert db.read_now(lambda c: allocate.seats_left_on(c, "plus", 1, True)) == 0
    with pytest.raises(SoldOut):
        db.write_now(lambda c: orders.create_on(c, other, excl, DAY + 61))


def test_别人的票升不了(db):
    seed_people(db)
    other = make_user(db, "other@example.com")
    add_account(db, "acc-1")
    _, mine, _ = _buy(db, USER, DAY)
    with pytest.raises(Denied):
        db.write_now(lambda c: orders.create_upgrade_on(
            c, other, mine.entitlement_id, DAY + 60))


def test_已经是独享的人没有升级这回事(db):
    seed_people(db)
    add_account(db, "acc-1")
    excl = offers.offer_id_of("plus", 1, offers.DEFAULT_DAYS)
    _, ent, _ = _buy(db, USER, DAY, excl)
    with pytest.raises(Denied):
        db.write_now(lambda c: orders.create_upgrade_on(
            c, USER, ent.entitlement_id, DAY + 60))


def test_过期的票不能补差价升(db):
    """到期之后「剩余天数」是 0，差价也是 0。那时候用户真正要的是重新买一张，
    而不是付 0 块钱把车型改了——那会白送他一个独享。"""
    seed_people(db)
    add_account(db, "acc-1")
    _, ent, _ = _buy(db, USER, DAY)
    with pytest.raises(Denied):
        db.write_now(lambda c: orders.create_upgrade_on(
            c, USER, ent.entitlement_id, ent.ends_at + 1))


def test_已经是独享的人听到的是这句话(db):
    """独享的人点升级时，他要听到的是「你已经是独享了」——不是从差价那条
    路漏出来的「不用补差价，找客服换」。两句话都拒了这笔单，但只有第一句
    解释了**为什么**他不用做任何事。

    这条断言是变异测试逼出来的：拿掉 `seats <= 1` 那道检查之后，差价算出来
    正好是 0（自己减自己），于是还是被「差价 <= 0」拦住——测试照样绿。
    所以判据不能只是「抛了 Denied」，要说清是哪一句。
    """
    seed_people(db)
    add_account(db, "acc-1")
    excl = offers.offer_id_of("plus", 1, offers.DEFAULT_DAYS)
    _, ent, _ = _buy(db, USER, DAY, excl)
    with pytest.raises(Denied) as caught:
        db.write_now(lambda c: orders.create_upgrade_on(
            c, USER, ent.entitlement_id, DAY + 60))
    assert "已经是独享" in str(caught.value)


def test_过期的票听到的是重新买一张而不是不用补差价(db):
    """到期的人点升级，他要听到的是「这张票已经到期了，重新买一张独享比
    补差价更合适」——不是从差价那条路漏出来的「不用补差价，找客服换」。

    **为什么必须断言到句子这一层**：这张票的剩余天数是负数，差价算出来
    就是 0，于是「差价 <= 0」那道检查也能拒掉它，测试照样绿。两句都拒单，
    但只有第一句告诉了他下一步该干什么。（变异测试 UP13 就是这么暴露的。）

    顺带记一个**够不着**的状态：作废（revoked）而到期时间还在将来的票，
    在这个状态机里不存在——`_apply_replay` 只在「一笔已付款订单都不剩」时
    写作废，而那时候 `ends_at` 同时被写成 0；唯一另一条写作废的路是注销
    （`deletion.due_on`），而那一步之后这个人已经登不进来了。所以
    `usable` 这道判据能拦住的、真的会发生的只有「过期」这一种。
    """
    seed_people(db)
    add_account(db, "acc-1")
    _, ent, _ = _buy(db, USER, DAY)
    with pytest.raises(Denied) as caught:
        db.write_now(lambda c: orders.create_upgrade_on(
            c, USER, ent.entitlement_id, ent.ends_at + 1))
    assert "已经到期" in str(caught.value)
