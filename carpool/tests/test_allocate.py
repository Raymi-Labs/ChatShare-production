"""分座规则：谁上哪辆车，一辆车能坐几个人。

两条规则是访谈定的，而且两条都**只在几个人的组合上才看得出来对不对**：

  * 先填满再开新号 —— 一个空号和一个坐了两人的号都在候选里时，新人去哪；
  * 座位上限取车上最小的车型 —— 一个号上混着 3 人车和 5 人车的乘客时，
    这辆车到底能坐几个。

第二条尤其容易写错成「按新人的车型算」。那样单看每一笔都对，
只有把两种车型放进同一辆车才看得出有人被挤了。
"""
from __future__ import annotations

import sqlite3

import pytest

from carpool import allocate, clock
from carpool.errors import SoldOut
from tests.conftest import make_user


def add_account(db, account_id, tier="plus", purpose="paid", status="active",
                created_at=None, exclusive_user=None):
    db.write_now(lambda c: c.execute(
        """INSERT INTO accounts(account_id, tier, purpose, status, created_at, exclusive_user)
           VALUES (?,?,?,?,?,?)""",
        (account_id, tier, purpose, status,
         clock.now() if created_at is None else created_at, exclusive_user)))
    from tests.conftest import profile_account
    from carpool import accounts
    profile_account(db, account_id)
    db.write_now(lambda c: accounts.put_credentials_on(c, account_id, session_token="synthetic-fixture"))


USER = "u_seed"
ORDER = "o_seed"


def seed_people(db):
    """权益要指向一个真实用户和一笔真实订单——外键是真的，不是摆设。"""
    now = clock.now()
    def job(conn):
        conn.execute(
            """INSERT OR IGNORE INTO users(user_id, email, password_hash, status,
                                           verified_at, created_at)
               VALUES (?,?,?,'active',?,?)""",
            (USER, f"{USER}@example.com", "x", now, now))
        conn.execute(
            """INSERT OR IGNORE INTO orders(order_id, user_id, offer_id, kind, tier,
                                            seats, days, amount_minor, status,
                                            created_at, paid_at)
               VALUES (?,?,?,'purchase','plus',3,30,3100,'paid',?,?)""",
            (ORDER, USER, "plus-3-30d", now, now))
    db.write_now(job)


def seat_them(db, account_id, vehicle, seat, state="active", user=USER):
    """直接放一个人到车上（不走分座），用来摆出一个已知的局面。"""
    seed_people(db)
    def job(conn):
        conn.execute(
            """INSERT INTO entitlements(entitlement_id, user_id, tier, seats,
                                        source_order_id, starts_at, ends_at,
                                        retained_until, state, created_at)
               VALUES (?,?,?,?,?,?,?,?, 'active', ?)""",
            (f"e_{seat}_{account_id}", user, "plus", vehicle, ORDER,
             clock.now(), clock.now() + 86400, clock.now() + 3 * 86400, clock.now()))
        conn.execute(
            """INSERT INTO seat_bindings(entitlement_id, seat, state, reason,
                                        assigned_at, account_id, vehicle)
               VALUES (?,?,?, 'assign', ?, ?, ?)""",
            (f"e_{seat}_{account_id}", seat, state, clock.now(), account_id, vehicle))
    db.write_now(job)


# ---------------------------------------------------------------- 空号


def test_an_empty_account_takes_any_vehicle(db):
    add_account(db, "acc-1")
    assert allocate.pick_on(_conn(db), "plus", 5) == "acc-1"
    assert allocate.has_room_on(_conn(db), "acc-1", 5) is True
    assert allocate.has_room_on(_conn(db), "acc-1", 3) is True
    assert allocate.has_room_on(_conn(db), "acc-1", 1) is True


def _conn(db):
    """一个读连接。这些函数只读，除了 assign。"""
    return db._connect()


# ---------------------------------------------------------------- 上限取最小车型


def test_the_cap_is_the_smallest_vehicle_on_the_car(db):
    """3 人车的乘客在车上，这辆车就最多 3 个人——后来买 5 人车的人
    也是这 3 个人之一。反过来算（按新人的车型），第 4 个人会进来，
    而 3 人车那位的同车人数就超出了他买的东西。"""
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=3, seat="seat-1")
    conn = _conn(db)
    assert allocate.seat_cap_on(conn, "acc-1") == 3
    assert allocate.occupants_on(conn, "acc-1") == 1
    # 3 人车：还能坐 2 个，第三位就满了。
    assert allocate.has_room_on(conn, "acc-1", 3) is True
    seat_them(db, "acc-1", vehicle=5, seat="seat-2")
    assert allocate.seat_cap_on(conn, "acc-1") == 3
    seat_them(db, "acc-1", vehicle=5, seat="seat-3")
    assert allocate.has_room_on(conn, "acc-1", 5) is False, "3 人车满了还放人进来"
    assert allocate.has_room_on(conn, "acc-1", 3) is False


def test_a_five_seat_car_will_not_take_a_fourth_when_a_three_seat_rider_is_on(db):
    """同一件事，专挑最刺眼的那个组合：5 人车上坐了 4 个 5 人车乘客，
    现在来一位 3 人车乘客。他不能上——他上来以后这辆车就有 5 个人，
    而他买的是 3 人车。"""
    add_account(db, "acc-1")
    for i in range(1, 5):
        seat_them(db, "acc-1", vehicle=5, seat=f"seat-{i}")
    conn = _conn(db)
    assert allocate.occupants_on(conn, "acc-1") == 4
    assert allocate.has_room_on(conn, "acc-1", 3) is False
    # 而第 5 个 5 人车乘客可以上。
    assert allocate.has_room_on(conn, "acc-1", 5) is True


def test_an_unknown_vehicle_does_not_squeeze_the_car(db):
    """迁移来的旧行没有车型（vehicle=0）。把它当成「0 人车」会把整辆车的
    上限压成 0，整车再也接不了人。"""
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=0, seat="seat-1")
    assert allocate.seat_cap_on(_conn(db), "acc-1") == 0
    assert allocate.has_room_on(_conn(db), "acc-1", 5) is True


# ---------------------------------------------------------------- 先填满再开新号


def test_a_new_passenger_fills_the_car_that_already_has_people(db):
    add_account(db, "acc-early", created_at=1000)
    add_account(db, "acc-late", created_at=2000)
    seat_them(db, "acc-early", vehicle=5, seat="seat-1")
    seat_them(db, "acc-early", vehicle=5, seat="seat-2")
    # acc-late 是空的，acc-early 有两个人。
    assert allocate.pick_on(_conn(db), "plus", 5) == "acc-early"


def test_when_two_cars_are_as_full_the_older_one_wins(db):
    """平手要有确定的答案，否则同一批号上的分布会随 SQL 的返回顺序漂移，
    而「他为什么在这个号上」就答不出来了。"""
    add_account(db, "acc-newer", created_at=2000)
    add_account(db, "acc-older", created_at=1000)
    seat_them(db, "acc-newer", vehicle=5, seat="seat-1")
    seat_them(db, "acc-older", vehicle=5, seat="seat-1")
    assert allocate.pick_on(_conn(db), "plus", 5) == "acc-older"


def test_an_empty_account_is_used_only_when_nothing_else_fits(db):
    add_account(db, "acc-full", created_at=1000)
    add_account(db, "acc-empty", created_at=2000)
    for i in range(1, 4):
        seat_them(db, "acc-full", vehicle=3, seat=f"seat-{i}")
    # acc-full 满了（3 人车 3 个位子），所以只能开空号。
    assert allocate.pick_on(_conn(db), "plus", 3) == "acc-empty"


def test_a_full_pool_sells_out(db):
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=3, seat="seat-1")
    seat_them(db, "acc-1", vehicle=3, seat="seat-2")
    seat_them(db, "acc-1", vehicle=3, seat="seat-3")
    with pytest.raises(SoldOut):
        allocate.pick_on(_conn(db), "plus", 3)


# ---------------------------------------------------------------- 不混的地方


def test_tiers_do_not_mix(db):
    add_account(db, "acc-pro", tier="pro")
    with pytest.raises(SoldOut):
        allocate.pick_on(_conn(db), "plus", 5)
    assert allocate.pick_on(_conn(db), "pro", 5) == "acc-pro"


def test_free_fleet_and_off_accounts_are_not_for_sale(db):
    add_account(db, "acc-free", purpose="free")
    add_account(db, "acc-off", purpose="off")
    add_account(db, "acc-paused", status="paused")
    with pytest.raises(SoldOut):
        allocate.pick_on(_conn(db), "plus", 5)


# ---------------------------------------------------------------- 独享


def test_exclusive_only_takes_an_empty_account(db):
    """往一个已经有人的号上派独享，等于把原来那几位买的东西改掉了。"""
    add_account(db, "acc-shared", created_at=1000)
    seat_them(db, "acc-shared", vehicle=5, seat="seat-1")
    add_account(db, "acc-empty", created_at=2000)
    assert allocate.pick_on(_conn(db), "plus", 1, exclusive=True) == "acc-empty"


def test_exclusive_takes_the_oldest_empty_account(db):
    add_account(db, "acc-newer", created_at=2000)
    add_account(db, "acc-older", created_at=1000)
    assert allocate.pick_on(_conn(db), "plus", 1, exclusive=True) == "acc-older"


def test_exclusive_sells_out_when_every_account_has_somebody(db):
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=5, seat="seat-1")
    with pytest.raises(SoldOut):
        allocate.pick_on(_conn(db), "plus", 1, exclusive=True)


def test_an_exclusive_account_takes_nobody_else(db):
    seed_people(db)
    add_account(db, "acc-1", exclusive_user=USER)
    with pytest.raises(SoldOut):
        allocate.pick_on(_conn(db), "plus", 5)


# ---------------------------------------------------------------- 上位


def add_order_hold(db, account_id, seat, vehicle, order_id=None):
    """放一笔还没付钱的订单，占着这个号上的这个位子。

    「下单即占座」在表里就是这一行：`hold_account_id` + `hold_seat`。
    """
    seed_people(db)
    db.write_now(lambda c: c.execute(
        """INSERT INTO orders(order_id, user_id, offer_id, kind, tier, seats, days,
                              amount_minor, status, created_at,
                              hold_seat, hold_account_id)
           VALUES (?,?,?,'purchase','plus',?,30,3100,'pending',?,?,?)""",
        (order_id or f"o_hold_{account_id}_{seat}", USER,
         f"plus-{vehicle}-30d", vehicle, clock.now(), seat, account_id)))


def new_entitlement(db, entitlement_id="e_new"):
    """一笔刚付款、还没上位的权益。外键是真的，所以它得存在。"""
    seed_people(db)
    now = clock.now()
    db.write_now(lambda c: c.execute(
        """INSERT INTO entitlements(entitlement_id, user_id, tier, seats,
                                    source_order_id, starts_at, ends_at,
                                    retained_until, state, created_at)
           VALUES (?,?,?,?,?,?,?,?, 'active', ?)""",
        (entitlement_id, USER, "plus", 5, ORDER, now, now + 86400,
         now + 3 * 86400, now)))
    return entitlement_id


def test_assign_takes_the_lowest_free_seat_on_that_car(db):
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=5, seat="seat-2")
    new_entitlement(db)
    account_id, seat = db.write_now(
        lambda c: allocate.assign_on(c, "e_new", "plus", 5))
    assert (account_id, seat) == ("acc-1", "seat-1"), "该补空位而不是往后排"


def test_assign_marks_an_exclusive_account_as_taken(db):
    add_account(db, "acc-1")
    new_entitlement(db)
    db.write_now(lambda c: allocate.assign_on(c, "e_new", "plus", 1, exclusive=True))
    row = db.read_now(lambda c: dict(c.execute(
        "SELECT exclusive_user FROM accounts WHERE account_id='acc-1'").fetchone()))
    assert row["exclusive_user"] is not None and row["exclusive_user"] != ""


def test_a_retained_passenger_still_holds_their_seat(db):
    """到期但还在保留期的人占着位子——不算的话，把一个还能续费回来的人的
    位子卖给了别人，而他回来时车已经满了。"""
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=3, seat="seat-1", state="retained")
    conn = _conn(db)
    assert allocate.occupants_on(conn, "acc-1") == 1
    assert allocate.has_room_on(conn, "acc-1", 3) is True
    seat_them(db, "acc-1", vehicle=3, seat="seat-2")
    seat_them(db, "acc-1", vehicle=3, seat="seat-3")
    assert allocate.has_room_on(conn, "acc-1", 3) is False


def test_seats_are_scoped_to_the_account(db):
    """每个号都有自己的 seat-1：一个号上的 seat-1 被占了，不影响另一个号
    能不能给出 seat-1。"""
    add_account(db, "acc-pro", tier="pro")     # 不参与 plus 的分座
    add_account(db, "acc-plus")
    seat_them(db, "acc-pro", vehicle=3, seat="seat-1")
    new_entitlement(db)
    account_id, seat = db.write_now(lambda c: allocate.assign_on(c, "e_new", "plus", 3))
    assert (account_id, seat) == ("acc-plus", "seat-1")

    # 同一个号上的第二位拿到 seat-2，而不是又给一个 seat-1。
    second = new_entitlement(db, "e_new2")
    _, seat2 = db.write_now(lambda c: allocate.assign_on(c, second, "plus", 3))
    assert seat2 == "seat-2"


def test_a_seat_cannot_be_handed_to_two_people(db):
    """`assign_on` 里的「找不到空位」那条检查：候选人说装得下、这里却没位子，
    说明两处对「几位」的看法不一致。宁可报错，也不硬塞一个会撞号的席位。"""
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=5, seat="seat-1")
    # 一个号上的人数被写成了 1（占着 seat-9，超出了 5 个名字的范围）：
    # 这种不一致只可能来自别处的 bug，而它必须在这里被拦下。
    stray = new_entitlement(db, "e_x")
    db.write_now(lambda c: c.execute(
        """INSERT INTO seat_bindings(entitlement_id, seat, state, reason,
                                     assigned_at, account_id, vehicle)
           VALUES (?,'seat-9','active','assign',?,'acc-1',0)""", (stray, clock.now())))
    assert allocate.occupants_on(_conn(db), "acc-1") == 2
    new_entitlement(db)
    _, seat = db.write_now(lambda c: allocate.assign_on(c, "e_new", "plus", 5))
    assert seat in ("seat-2", "seat-3", "seat-4", "seat-5")


# ---------------------------------------------------------------- 待支付占位


def test_a_pending_order_holds_the_seat(db):
    """下单即占座。不算这一份的话，三个人同时下单会卖出四个位子——
    每个人都以为自己买到了，而其中一个人回来付款时车上已经没有他的位子。"""
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=3, seat="seat-1")
    assert allocate.occupants_on(_conn(db), "acc-1") == 1

    # 一笔还没付钱的订单，占 seat-2。
    add_order_hold(db, "acc-1", seat="seat-2", vehicle=3)
    assert allocate.occupants_on(_conn(db), "acc-1") == 2, "待支付订单没有占座"
    assert allocate.held_seats_on(_conn(db), "acc-1") == {"seat-1", "seat-2"}

    # 第三个人还能上，第四个人不能。
    assert allocate.has_room_on(_conn(db), "acc-1", 3) is True
    add_order_hold(db, "acc-1", seat="seat-3", vehicle=3)
    assert allocate.has_room_on(_conn(db), "acc-1", 3) is False


def test_a_hold_makes_the_car_smaller_too(db):
    """占位的那笔订单买的是 3 人车，所以这辆车现在最多坐 3 个——
    和已经坐上去的人一样算。"""
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=5, seat="seat-1")
    assert allocate.seat_cap_on(_conn(db), "acc-1") == 5
    add_order_hold(db, "acc-1", seat="seat-2", vehicle=3)
    assert allocate.seat_cap_on(_conn(db), "acc-1") == 3


def test_next_seat_skips_the_held_one(db):
    """下单挑位子时要跳过别人占着的那个号位，否则两个人会拿到同一个席位号。"""
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=5, seat="seat-1")
    add_order_hold(db, "acc-1", seat="seat-2", vehicle=5)
    assert allocate.next_seat_on(_conn(db), "acc-1", 5) == "seat-3"


# ---------------------------------------------------------------- 一个位子一个人


def test_two_people_cannot_share_a_seat(db):
    """**两个人坐在同一个席位上，就是互相看得见对方的对话。**

    没有这条不变式，两次指派撞到同一个 (号, 位子) 时两边都写成功，
    而没有任何一步会失败——只在两个人往后打开侧栏时才看得出来。
    所以它由唯一的索引拦，不靠调用方记得先查一次。
    """
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=3, seat="seat-1")
    other = new_entitlement(db, "e_other")
    with pytest.raises(allocate.SoldOut, match="reserved seat"):
        db.write_now(lambda c: allocate.assign_on(
            c, other, "plus", 3, account_id="acc-1", seat="seat-1"))
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM seat_bindings WHERE account_id='acc-1' AND state='active'"
    ).fetchone()[0]) == 1
    # The database still protects callers that bypass the allocation function.
    with pytest.raises(sqlite3.IntegrityError):
        db.write_now(lambda c: c.execute(
            "INSERT INTO seat_bindings(entitlement_id,seat,state,reason,assigned_at,account_id,vehicle) "
            "VALUES (?,'seat-1','active','assign',0,'acc-1',3)", (other,)))


def test_a_freed_seat_can_be_taken_again(db):
    """位子放掉了历史行还在。约束是**部分的**：只算还占着的行，
    否则同一个 seat-1 被不同的人先后坐过就会互相挡住。"""
    add_account(db, "acc-1")
    seat_them(db, "acc-1", vehicle=3, seat="seat-1")
    db.write_now(lambda c: c.execute(
        "UPDATE seat_bindings SET state='released' WHERE account_id='acc-1'"))
    other = new_entitlement(db, "e_other")
    account, seat = db.write_now(lambda c: allocate.assign_on(
        c, other, "plus", 3, account_id="acc-1", seat="seat-1"))
    assert (account, seat) == ("acc-1", "seat-1")


# ---------------------------------------------------------------- 页面说的和买的一致


@pytest.mark.parametrize("tier,vehicle", [("plus", 5), ("plus", 3), ("plus", 1)])
def test_what_the_page_promises_checkout_honours(db, tier, vehicle):
    """「还剩 N 个席位」和「点下去买得到」必须是同一句话。

    商品页读 `seats_left_on`，下单走 `pick_on`。两个函数分开实现，
    所以它们会漂移——页面说还有、点下去报售罄，是把用户当成了并发事故的报错页。
    """
    add_account(db, "acc-1")
    exclusive = vehicle == 1
    assert allocate.seats_left_on(_conn(db), tier, vehicle, exclusive) > 0
    assert allocate.pick_on(_conn(db), tier, vehicle, exclusive) == "acc-1"

    # 卖满之后两个说法一起翻转。
    for index in range(1, vehicle + 1):
        seat_them(db, "acc-1", vehicle=vehicle, seat=f"seat-{index}")
    assert allocate.seats_left_on(_conn(db), tier, vehicle, exclusive) == 0
    with pytest.raises(SoldOut):
        allocate.pick_on(_conn(db), tier, vehicle, exclusive)


def test_the_page_counts_the_second_car_too(db):
    add_account(db, "acc-full", created_at=1000)
    add_account(db, "acc-empty", created_at=2000)
    for index in range(1, 4):
        seat_them(db, "acc-full", vehicle=3, seat=f"seat-{index}")
    assert allocate.seats_left_on(_conn(db), "plus", 3) == 3, "空号上的位子没算进去"
