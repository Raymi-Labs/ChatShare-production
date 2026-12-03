"""释放清理：清四样、读回验证、没清干净不放回池子（方案 3.3 / 4.6）。"""
import asyncio

import pytest

from chatshare.errors import Conflict, Cooling
from chatshare.pool import allocate, release
from chatshare.upstream.gate import Gate
from test_pool_fixtures import NOW, ensure_user, make_account, rows

TARGETS = release.CLEANUP_TARGETS


def run(coro):
    return asyncio.run(coro)


class FakeCleaner:
    """假的 upstream/client.py：清除和读回都在内存里做。"""

    def __init__(self, *, keeps=(), fail_on=None):
        self.store = {t: ["上一个人留下的东西"] for t in TARGETS}
        self.keeps = set(keeps)          # 清不掉的（模拟没清干净）
        self.fail_on = fail_on           # 中途报错的
        self.calls = []

    async def clear(self, lease, target):
        self.calls.append(("clear", target, lease.account_id, lease.egress_url))
        if self.fail_on == target:
            raise RuntimeError("上游 500")
        if target not in self.keeps:
            self.store[target] = []

    async def read_back(self, lease, target):
        self.calls.append(("read_back", target, lease.account_id, lease.egress_url))
        return self.store[target]


def signup(db, account_id, *, lifecycle="normal"):
    return make_account(db, account_id=account_id, lifecycle=lifecycle)


def queue(db):
    return rows(db, "SELECT * FROM ops_queue WHERE kind='release_cleanup' ORDER BY id")


def test_清空四样并读回验证才放回池子(db):
    account = signup(db, "a_1")
    cleaner = FakeCleaner()

    result = run(release.release_account(db, account, gate=Gate(db), cleaner=cleaner))

    assert result.ok is True
    assert set(result.cleaned) == set(TARGETS) and result.remaining == ()
    # 四样都清了，而且每样都读了回来对账（清 + 读回 = 8 次调用）。
    assert [c[0] for c in cleaner.calls] == ["clear", "read_back"] * 4
    assert rows(db, "SELECT status FROM accounts WHERE account_id='a_1'")[0]["status"] == "normal"
    # 队列那一行由 ops 关——「这个号清干净了没有」只能有一个记录的地方。


def test_没清干净就不能标记为可再分配(db):
    """记忆没清掉，号就不许回池子——否则上一个人的信息会进下一个人的对话。"""
    account = signup(db, "a_1")
    cleaner = FakeCleaner(keeps={"memories"})

    result = run(release.release_account(db, account, gate=Gate(db), cleaner=cleaner))

    assert result.ok is False and [t for t, _ in result.remaining] == ["memories"]
    assert rows(db, "SELECT status FROM accounts WHERE account_id='a_1'")[0]["status"] == "probing"
    with pytest.raises(Exception):
        run(allocate.find_paid_candidate(db, tier="plus", vehicle=3))


def test_清理中断要留待办而且不吞异常(db):
    account = signup(db, "a_1")
    gate = Gate(db)
    cleaner = FakeCleaner(fail_on="workspace")

    with pytest.raises(RuntimeError, match="500"):
        run(release.release_account(db, account, gate=gate, cleaner=cleaner))

    assert rows(db, "SELECT status FROM accounts WHERE account_id='a_1'")[0]["status"] == "probing"
    # 队列那一行保持未关（待办由 ops 写、由 ops 关），号仍然是不可分配的。
    # 闸口的许可必须还回去，否则在途计数会一直挂着。
    assert gate.counters.account_inflight(account) == 0
    assert [e["verdict"] for e in rows(
        db, "SELECT * FROM health_events WHERE account_id='a_1'")] == ["network_error"]


def test_清理要经闸口(db, seed):
    """出网点只有一个：出口与指纹由闸口定，调用方不许自己挑。"""
    account = seed()
    cleaner = FakeCleaner()

    run(release.release_account(db, account, gate=Gate(db), cleaner=cleaner))

    assert all(c[2] == account and c[3].startswith("http") for c in cleaner.calls)


def test_冷却中的号不动手(db, seed):
    """被闸口挡下就什么都别改，由调用方稍后重试。"""
    account = seed()
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET cooldown_until=? WHERE account_id=?",
                     (NOW + 600, account))
    cleaner = FakeCleaner()

    with pytest.raises(Cooling):
        run(release.release_account(db, account, gate=Gate(db), cleaner=cleaner))

    assert cleaner.calls == []
    assert rows(db, "SELECT status FROM accounts WHERE account_id=?",
                (account,))[0]["status"] == "normal"
    assert queue(db) == []


def test_号上还有人就不能清理(db):
    account = signup(db, "a_1")
    ensure_user(db, "u_1")
    with db.write() as conn:
        conn.execute("INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at,"
                     " ends_at, created_at) VALUES ('e_1','u_1','plus',3,?,?,?)",
                     (NOW, NOW + 86400, NOW))
        conn.execute("INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
                     " VALUES ('e_1','a_1','active','assign',?)", (NOW,))

    with pytest.raises(Conflict, match="活跃的付费席位"):
        run(release.release_account(db, account, gate=Gate(db), cleaner=FakeCleaner()))


def test_Free用户挂着也不能清理(db):
    account = signup(db, "a_1")
    ensure_user(db, "u_free")
    with db.write() as conn:
        conn.execute("INSERT INTO free_mounts(user_id, account_id, mounted_at) VALUES (?,'a_1',?)",
                     ("u_free", NOW))

    with pytest.raises(Conflict, match="Free 用户"):
        run(release.release_account(db, account, gate=Gate(db), cleaner=FakeCleaner()))


def test_人工下线的号要先恢复(db):
    account = signup(db, "a_1", lifecycle="disabled")
    with pytest.raises(Conflict, match="已下线"):
        run(release.release_account(db, account, gate=Gate(db), cleaner=FakeCleaner()))


def test_清理完的号可以再分配(db):
    account = signup(db, "a_1")
    run(release.release_account(db, account, gate=Gate(db), cleaner=FakeCleaner()))

    assert run(allocate.find_paid_candidate(db, tier="plus", vehicle=3)) == "a_1"
