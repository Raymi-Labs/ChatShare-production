"""换号与换回、补时、席位保留（方案 4.6 / PRD Q70、Q75、Q76）。"""
import asyncio

import pytest

from chatshare import ids
from chatshare.errors import NoCapacity
from chatshare.pool import accounts, allocate, swap
from test_pool_fixtures import (DAY, NOW, ensure_user, make_account, make_entitlement,
                                rows)

HOUR = 3600


def run(coro):
    return asyncio.run(coro)


def seat_on(db, account_id, *, tier="plus", vehicle=3, user_id=None, state="active"):
    """把一个付费乘客安排到某个号上，返回 (user_id, entitlement_id, seat_id)。"""
    user_id = user_id or ids.user_id()
    ensure_user(db, user_id)
    entitlement_id = make_entitlement(db, user_id=user_id, tier=tier, vehicle=vehicle)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
            " VALUES (?,?,?, 'assign', ?)",
            (entitlement_id, account_id, state, NOW),
        )
        seat_id = conn.execute("SELECT MAX(id) FROM seats").fetchone()[0]
        conn.execute("UPDATE entitlements SET home_account_id=? WHERE entitlement_id=?",
                     (account_id, entitlement_id))
    return user_id, entitlement_id, seat_id


def active_seat_on(db, account_id):
    got = rows(db, "SELECT * FROM seats WHERE account_id=? AND state='active'", (account_id,))
    return got[0] if got else None


def compensate_row(db, entitlement_id):
    got = rows(db, "SELECT * FROM compensations WHERE entitlement_id=?", (entitlement_id,))
    return got[0] if got else None


def ends_at(db, entitlement_id):
    return rows(db, "SELECT ends_at FROM entitlements WHERE entitlement_id=?",
                (entitlement_id,))[0]["ends_at"]


def make_conversation(db, conv_id, owner_id, account_id):
    with db.write() as conn:
        conn.execute(
            "INSERT INTO conversations(conv_id, owner_id, account_id, title, mode, created_at,"
            " updated_at) VALUES (?,?,?,?,'writable',?,?)",
            (conv_id, owner_id, account_id, "旧对话", NOW, NOW))


def test_故障换号_付费用户换到同档同车型健康号(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    user_id, entitlement_id, old_seat = seat_on(db, "a_bad")

    swaps = run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))

    assert len(swaps) == 1 and swaps[0].to_account_id == "a_good"
    assert active_seat_on(db, "a_bad") is None                     # 原席位不再在座
    retained = rows(db, "SELECT * FROM seats WHERE id=?", (old_seat,))[0]
    assert retained["state"] == "retained" and retained["released_at"] is None
    new_seat = active_seat_on(db, "a_good")
    assert new_seat["reason"] == "swap" and new_seat["prev_seat_id"] == old_seat
    records = rows(db, "SELECT * FROM swap_records WHERE user_id=?", (user_id,))
    assert records[0]["from_account_id"] == "a_bad"
    assert records[0]["to_account_id"] == "a_good"
    assert records[0]["swapped_back_at"] is None


def test_补时按小时向上取整(db):
    """从第一次无法使用到能用上新号，按小时向上取整（PRD Q75）。"""
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    user_id, entitlement_id, _ = seat_on(db, "a_bad")
    before = ends_at(db, entitlement_id)
    with db.write() as conn:   # 一小时零一分钟前开始用不了
        conn.execute("UPDATE state_cards SET since=? WHERE account_id='a_bad'",
                     (NOW - HOUR - 60,))

    run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))

    compensation = compensate_row(db, entitlement_id)
    assert compensation["seconds"] == 2 * HOUR
    assert compensation["reason"] == "fault"
    assert ends_at(db, entitlement_id) == before + 2 * HOUR


def test_人工下线记成人工补时(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    user_id, entitlement_id, _ = seat_on(db, "a_bad")
    run(accounts.disable(db, "a_bad", "运营下线", at=NOW - HOUR - 60))

    run(swap.swap_for_account(db, "a_bad", reason="人工下线", at=NOW))

    compensation = compensate_row(db, entitlement_id)
    assert compensation["reason"] == "manual"
    assert compensation["seconds"] == 2 * HOUR


def test_保留的席位不卖给别人(db):
    """原号席位保留 7 天，期间不卖给别人（PRD Q70）——包括号恢复以后。"""
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_donor", plan="plus")
    for _ in range(3):
        seat_on(db, "a_bad")
    run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))

    # 三个席位全保留在原号上，原号恢复健康后也还占着三个座位。
    assert len(rows(db, "SELECT * FROM seats WHERE account_id='a_bad' AND state='retained'")) == 3
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET status='normal', since=? WHERE account_id='a_bad'", (NOW,))
    with pytest.raises(NoCapacity):
        run(allocate.find_paid_candidate(db, tier="plus", vehicle=3))


def test_临时号上的对话标成暂时打不开(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    user_id, entitlement_id, _ = seat_on(db, "a_bad")
    make_conversation(db, "c_1", user_id, "a_bad")

    run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))

    assert rows(db, "SELECT mode FROM conversations WHERE conv_id='c_1'")[0]["mode"] == "unavailable"


def test_换不到车就进管理员待办_补时继续累计(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    user_id, entitlement_id, _ = seat_on(db, "a_bad")
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET since=? WHERE account_id='a_bad'", (NOW - HOUR,))

    swaps = run(swap.handle_faults(db, at=NOW))

    assert swaps[0].to_account_id is None
    assert compensate_row(db, entitlement_id) is None          # 还没换到车，先不补
    pending = rows(db, "SELECT * FROM ops_queue WHERE kind='no_capacity'")
    # 待办挂在权益上：要补的是这个人的席位。
    assert pending[0]["state"] == "open" and pending[0]["subject"] == entitlement_id

    # 有车了，下一轮接着换；补时从最开始那次用不了算起。
    make_account(db, account_id="a_good", plan="plus")
    later = run(swap.handle_faults(db, at=NOW + 3 * HOUR))

    assert later[0].to_account_id == "a_good"
    assert compensate_row(db, entitlement_id)["seconds"] == 4 * HOUR


def test_同档其他车型也能换_不加钱(db):
    """PRD Q76：找不到同车型就先放到同档有空位的其他车型，不加钱。"""
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_bigger", plan="plus")
    seat_on(db, "a_bigger", vehicle=5)
    user_id, entitlement_id, _ = seat_on(db, "a_bad", vehicle=3)

    swaps = run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))

    assert swaps[0].to_account_id == "a_bigger"
    assert rows(db, "SELECT vehicle FROM entitlements WHERE entitlement_id=?",
                (entitlement_id,))[0]["vehicle"] == 3      # 权益不变，不加钱


def test_试用乘客也一起换走(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    ensure_user(db, "u_trial")
    run(allocate.mount_trial(db, "u_trial"))
    with db.write() as conn:
        conn.execute("UPDATE trial_mounts SET account_id='a_bad' WHERE user_id='u_trial'")

    swaps = run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))

    assert swaps[0].user_id == "u_trial" and swaps[0].to_account_id == "a_good"
    assert rows(db, "SELECT * FROM trial_mounts WHERE user_id='u_trial' AND state='active'")[0][
        "account_id"] == "a_good"


def test_全局故障期间不换号(db):
    """官方宕机或本站事故时不换号：把所有人换一遍只会让 IP 乱跳。"""
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    seat_on(db, "a_bad")

    assert run(swap.handle_faults(db, at=NOW, outage=True)) == []
    assert active_seat_on(db, "a_bad") is not None


def test_故障号留在原出口不迁(db):
    """429/故障都不是换出口的理由（方案 4.5）：换号不动出口绑定。"""
    make_account(db, account_id="a_bad", plan="plus", egress_id="g_1", url="http://1:1")
    make_account(db, account_id="a_good", plan="plus", egress_id="g_2", url="http://2:1")
    seat_on(db, "a_bad")

    run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))

    assert run(accounts.egress_of(db, "a_bad")) == "g_1"


def test_原号连续正常二十四小时后换回(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    user_id, entitlement_id, old_seat = seat_on(db, "a_bad")
    run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))
    borrowed_seat = active_seat_on(db, "a_good")["id"]
    make_conversation(db, "c_home", user_id, "a_bad")
    make_conversation(db, "c_temp", user_id, "a_good")
    with db.write() as conn:
        conn.execute("UPDATE conversations SET mode='unavailable' WHERE conv_id='c_home'")

    assert run(swap.swap_back(db, entitlement_id, at=NOW + 23 * HOUR)) is None
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET status='normal', since=? WHERE account_id='a_bad'",
                     (NOW - 25 * HOUR,))
    result = run(swap.swap_back(db, entitlement_id, at=NOW + DAY))

    assert result.to_account_id == "a_bad"
    assert active_seat_on(db, "a_bad")["reason"] == "swap_back"
    assert active_seat_on(db, "a_good") is None
    assert rows(db, "SELECT * FROM seats WHERE id=?", (borrowed_seat,))[0]["state"] == "released"
    assert rows(db, "SELECT * FROM seats WHERE id=?", (old_seat,))[0]["state"] == "released"
    record = rows(db, "SELECT * FROM swap_records WHERE entitlement_id=?", (entitlement_id,))[0]
    assert record["swapped_back_at"] == NOW + DAY
    # 原号上的对话可以继续，临时号上的变只读。
    assert rows(db, "SELECT mode FROM conversations WHERE conv_id='c_home'")[0]["mode"] == "writable"
    assert rows(db, "SELECT mode FROM conversations WHERE conv_id='c_temp'")[0]["mode"] == "readonly"


def test_原号只是刚刚恢复还不换回(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    user_id, entitlement_id, _ = seat_on(db, "a_bad")
    run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))
    with db.write() as conn:   # 一小时前才恢复正常，还不够 24 小时
        conn.execute("UPDATE state_cards SET status='normal', since=? WHERE account_id='a_bad'",
                     (NOW + DAY - HOUR,))

    assert run(swap.swap_back(db, entitlement_id, at=NOW + DAY)) is None


def test_七天还没恢复就转永久并释放原席位(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    user_id, entitlement_id, old_seat = seat_on(db, "a_bad")
    run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))

    assert run(swap.finalize_retentions(db, at=NOW + 6 * DAY)) == []
    assert run(swap.finalize_retentions(db, at=NOW + 7 * DAY + 1)) == [old_seat]
    assert rows(db, "SELECT * FROM seats WHERE id=?", (old_seat,))[0]["state"] == "released"


def test_恢复了的号不等保留期(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    user_id, entitlement_id, old_seat = seat_on(db, "a_bad")
    run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW))
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET status='normal', since=? WHERE account_id='a_bad'",
                     (NOW - 2 * DAY,))

    assert run(swap.finalize_retentions(db, at=NOW + 8 * DAY)) == []
    assert rows(db, "SELECT * FROM seats WHERE id=?", (old_seat,))[0]["state"] == "retained"


def test_换完了就不再换第二次(db):
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    seat_on(db, "a_bad")

    assert len(run(swap.handle_faults(db, at=NOW))) == 1
    assert run(swap.handle_faults(db, at=NOW + 60)) == []


def test_补时可以换成商业模块的实现(db):
    """commerce.compensate 就绪后从这里接管，不复制一份商业逻辑。"""
    make_account(db, account_id="a_bad", plan="plus", health="fault")
    make_account(db, account_id="a_good", plan="plus")
    user_id, entitlement_id, _ = seat_on(db, "a_bad")
    before = ends_at(db, entitlement_id)
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET since=? WHERE account_id='a_bad'", (NOW - 600,))
    calls = []

    def fake_compensate(conn, entitlement_id, seconds, *, reason, detail, at):
        calls.append((entitlement_id, seconds, reason))
        return 0

    run(swap.swap_for_account(db, "a_bad", reason="账号故障", at=NOW,
                              compensate=fake_compensate))

    assert calls and calls[0][0] == entitlement_id and calls[0][1] == HOUR
    assert compensate_row(db, entitlement_id) is None            # 没走默认实现
    assert ends_at(db, entitlement_id) == before
