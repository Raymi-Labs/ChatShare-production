"""分车：付费、试用、Free（方案 4.2 / PRD Q58、Q68）。"""
import asyncio

import pytest

from chatshare import ids
from chatshare.errors import NoCapacity
from chatshare.pool import allocate
from test_pool_fixtures import (NOW, ensure_offer, ensure_user, make_account,
                                make_entitlement, make_user, rows)


def run(coro):
    return asyncio.run(coro)


def occupy(db, account_id, *, tier="plus", vehicle=3, state="active"):
    """让一个号上坐一个付费乘客。"""
    user_id = ids.user_id()
    make_user(db, user_id)
    entitlement_id = make_entitlement(db, user_id=user_id, tier=tier, vehicle=vehicle)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
            " VALUES (?,?,?, 'assign', ?)",
            (entitlement_id, account_id, state, NOW),
        )
    return entitlement_id


def test_付费先填同档同车型没坐满的车(db):
    make_account(db, account_id="a_partial", plan="plus", created_at=NOW)
    make_account(db, account_id="a_empty", plan="plus", created_at=NOW + 1)
    occupy(db, "a_partial")

    got = run(allocate.find_paid_candidate(db, tier="plus", vehicle=3))
    assert got == "a_partial"


def test_没坐满的车都满了就启用空号(db):
    make_account(db, account_id="a_full", plan="plus", created_at=NOW)
    make_account(db, account_id="a_empty", plan="plus", created_at=NOW + 1)
    for _ in range(3):
        occupy(db, "a_full")

    assert run(allocate.find_paid_candidate(db, tier="plus", vehicle=3)) == "a_empty"


def test_分不出车就抛NoCapacity(db):
    """售罄要在下单前挡住，不返回假成功。"""
    make_account(db, account_id="a_full", plan="plus")
    for _ in range(3):
        occupy(db, "a_full")

    with pytest.raises(NoCapacity):
        run(allocate.find_paid_candidate(db, tier="plus", vehicle=3))


def test_档位不同不能混坐(db):
    make_account(db, account_id="a_pro", plan="pro")
    occupy(db, "a_pro", tier="pro")

    with pytest.raises(NoCapacity):
        run(allocate.find_paid_candidate(db, tier="plus", vehicle=3))
    assert run(allocate.find_paid_candidate(db, tier="pro", vehicle=3)) == "a_pro"


def test_付款分配席位并记下本属号(db):
    make_account(db, account_id="a_1", plan="plus")
    user_id = make_user(db)
    entitlement_id = make_entitlement(db, user_id=user_id, tier="plus", vehicle=3)

    seat = run(allocate.assign_seat(db, entitlement_id))

    assert seat.account_id == "a_1" and seat.reason == "assign"
    assert run(allocate.seat_of(db, entitlement_id)).account_id == "a_1"
    with db.read() as conn:
        home = conn.execute("SELECT home_account_id FROM entitlements WHERE entitlement_id=?",
                            (entitlement_id,)).fetchone()[0]
    assert home == "a_1"


def test_下单占位也算占座(db):
    """schema：下单即占，避免并发超卖。不数占位就会把同一个位子卖两次。"""
    make_account(db, account_id="a_1", plan="plus")
    occupy(db, "a_1", vehicle=3)
    occupy(db, "a_1", vehicle=3)
    make_user(db, "u_hold")
    ensure_offer(db)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO orders(order_id, user_id, offer_id, tier, vehicle, days, amount_minor,"
            " status, hold_account_id, created_at)"
            " VALUES ('o_1','u_hold','plus-3-30d','plus',3,30,100,'pending','a_1',?)", (NOW,))

    with pytest.raises(NoCapacity):
        run(allocate.find_paid_candidate(db, tier="plus", vehicle=3))


def test_还没清干净的号不许再分配(db):
    """方案 8.3：分配器挑号前必须先过清理这一关（读回验证没通过就不行）。"""
    make_account(db, account_id="a_1", plan="plus")
    with db.write() as conn:
        conn.execute("INSERT INTO ops_queue(kind, subject, detail, state, created_at)"
                     " VALUES ('release_cleanup','a_1','seat:1 没清干净','open',?)", (NOW,))
    with pytest.raises(NoCapacity):
        run(allocate.find_paid_candidate(db, tier="plus", vehicle=3))

    with db.write() as conn:
        conn.execute("UPDATE ops_queue SET state='done' WHERE subject='a_1'")
    assert run(allocate.find_paid_candidate(db, tier="plus", vehicle=3)) == "a_1"


def test_坏车不接客(db):
    make_account(db, account_id="a_busy", plan="plus", health="busy")
    make_account(db, account_id="a_fault", plan="plus", health="fault")
    make_account(db, account_id="a_prob", plan="plus", lifecycle="probing")

    with pytest.raises(NoCapacity):
        run(allocate.find_paid_candidate(db, tier="plus", vehicle=3))


def test_独享车坐满就不再卖(db):
    make_account(db, account_id="a_ex", plan="plus")
    occupy(db, "a_ex", vehicle=1)

    with pytest.raises(NoCapacity):
        run(allocate.find_paid_candidate(db, tier="plus", vehicle=1))


def test_试用上空号或没卖满的拼车(db):
    make_account(db, account_id="a_full", plan="plus", created_at=NOW)
    make_account(db, account_id="a_exclusive", plan="plus", created_at=NOW + 1)
    make_account(db, account_id="a_partial", plan="plus", created_at=NOW + 2)
    make_account(db, account_id="a_empty", plan="plus", created_at=NOW + 3)
    for _ in range(3):
        occupy(db, "a_full")
    occupy(db, "a_exclusive", vehicle=1)
    occupy(db, "a_partial")

    # 满车和独享车都不接试用；空号优先（搭车的更少），空号上没有付费乘客。
    mounted = run(allocate.mount_trial(db, make_user(db)))
    assert mounted.account_id == "a_empty"


def test_试用只上未卖满的拼车(db):
    make_account(db, account_id="a_full", plan="plus")
    make_account(db, account_id="a_partial", plan="plus", created_at=NOW + 1)
    for _ in range(3):
        occupy(db, "a_full")
    occupy(db, "a_partial")

    assert run(allocate.mount_trial(db, make_user(db))).account_id == "a_partial"


def test_试用不占付费车位(db):
    make_account(db, account_id="a_1", plan="plus")
    occupy(db, "a_1", vehicle=3)

    run(allocate.mount_trial(db, ensure_user(db, "u_trial")))
    assert run(allocate.seat_count(db, "a_1")) == 1
    assert run(allocate.trial_count(db, "a_1")) == 1


def test_试用名额摊开而且每号最多十个(db):
    """上限是每个号 10 个（PRD Q58）；没到上限前摊着放，不把流量堆到一辆车上。"""
    make_account(db, account_id="a_1", plan="plus", created_at=NOW)
    make_account(db, account_id="a_2", plan="plus", created_at=NOW + 1)
    for i in range(10):
        run(allocate.mount_trial(db, ensure_user(db, f"u_{i}")))

    assert run(allocate.trial_count(db, "a_1")) == 5
    assert run(allocate.trial_count(db, "a_2")) == 5

    for i in range(10, 20):
        run(allocate.mount_trial(db, ensure_user(db, f"u_{i}")))
    assert run(allocate.trial_count(db, "a_1")) == 10
    with pytest.raises(NoCapacity, match="Free"):
        run(allocate.mount_trial(db, ensure_user(db, "u_20")))


def test_车坐满时试用下次进来换车(db):
    """付费用户上车把座位卖满，搭车的下次进入时换到别的号（方案 2.4）。"""
    make_account(db, account_id="a_1", plan="plus", created_at=NOW)
    make_account(db, account_id="a_2", plan="plus", created_at=NOW + 1)
    mount = run(allocate.mount_trial(db, ensure_user(db, "u_trial")))
    assert mount.account_id == "a_1"

    for _ in range(3):
        occupy(db, "a_1")

    moved = run(allocate.mount_trial(db, ensure_user(db, "u_trial")))
    assert moved.account_id == "a_2"
    assert run(allocate.trial_count(db, "a_1")) == 0
    ended = rows(db, "SELECT * FROM trial_mounts WHERE account_id='a_1'")
    assert ended[0]["state"] == "ended" and ended[0]["ended_at"] == NOW


def test_车繁忙时试用下次进来换车(db):
    """4.2：一辆车开始繁忙，已经在车上的试用乘客下次进入时换到别的车。"""
    make_account(db, account_id="a_1", plan="plus", created_at=NOW)
    make_account(db, account_id="a_2", plan="plus", created_at=NOW + 1)
    run(allocate.mount_trial(db, ensure_user(db, "u_trial")))
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET status='busy' WHERE account_id='a_1'")

    assert run(allocate.mount_trial(db, ensure_user(db, "u_trial"))).account_id == "a_2"


def test_换不到车就说没有容量(db):
    make_account(db, account_id="a_1", plan="plus")
    mount = run(allocate.mount_trial(db, ensure_user(db, "u_trial")))
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET status='fault' WHERE account_id='a_1'")
        conn.execute("UPDATE accounts SET status='probing' WHERE account_id='a_1'")

    with pytest.raises(NoCapacity, match="Free"):
        run(allocate.mount_trial(db, ensure_user(db, "u_trial")))
    # 旧挂载已经结束，不能挂在坏号上当没看见。
    assert rows(db, "SELECT * FROM trial_mounts WHERE id=?", (mount.id,))[0]["state"] == "ended"


def test_已经在合格的车上就不动(db):
    make_account(db, account_id="a_1", plan="plus")
    first = run(allocate.mount_trial(db, ensure_user(db, "u_trial")))
    again = run(allocate.mount_trial(db, ensure_user(db, "u_trial")))

    assert again.id == first.id and again.mounted_at == first.mounted_at
    assert len(rows(db, "SELECT * FROM trial_mounts WHERE user_id='u_trial'")) == 1


def test_Free挂载不限人数(db):
    make_account(db, account_id="a_free", plan="free")
    for i in range(25):
        run(allocate.mount_free(db, ensure_user(db, f"u_free_{i}")))

    assert len(rows(db, "SELECT * FROM free_mounts WHERE account_id='a_free'")) == 25


def test_Free没有号就没有容量(db):
    make_account(db, account_id="a_plus", plan="plus")
    with pytest.raises(NoCapacity):
        run(allocate.mount_free(db, ensure_user(db, "u_free")))


def test_Free挂载只在Free号上(db):
    make_account(db, account_id="a_free", plan="free")
    make_account(db, account_id="a_plus", plan="plus")

    mount = run(allocate.mount_free(db, ensure_user(db, "u_free")))
    assert mount.account_id == "a_free"
    assert rows(db, "SELECT * FROM free_mounts")[0]["account_id"] == "a_free"
