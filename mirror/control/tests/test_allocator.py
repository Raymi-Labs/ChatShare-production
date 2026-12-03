"""容量分配器与准入解耦（Phase 2 · 任务 2.2 / 2.6）。"""
import pytest

from mirror_control import allocator, seat_ids


class MemoryStore:
    """内存 store。席位号模拟数据库自增，**不由分配器计算**。"""

    def __init__(self, accounts):
        self._accounts = {a.account_id: [a.capacity, a.occupied, a.healthy]
                          for a in accounts}
        self._next_owner = 1
        self.occupations = []
        self.released = []

    def accounts(self):
        return [allocator.AccountSnapshot(account_id=aid, capacity=cap,
                                          occupied=occ, healthy=ok)
                for aid, (cap, occ, ok) in self._accounts.items()]

    def occupy(self, *, account_id, site, request_id):
        cap, occ, ok = self._accounts[account_id]
        self._accounts[account_id][1] = occ + 1
        seat = seat_ids.format_seat(site, self._next_owner)
        self._next_owner += 1
        self.occupations.append((account_id, seat, request_id))
        return seat

    def release(self, *, lease_id):
        self.released.append(lease_id)


def store(*snapshots):
    return MemoryStore([allocator.AccountSnapshot(*s) for s in snapshots])


def test_reserve_picks_the_emptiest_account():
    """优先填最空的账号，减少碎片（§4.2）。"""
    s = store(("a", 5, 4, True), ("b", 5, 1, True))
    lease = allocator.Allocator(s).reserve("public", "r1", qualified=True)
    assert isinstance(lease, allocator.Lease)
    assert lease.account_id == "b"
    assert lease.seat == "p-1"


def test_reserve_refuses_when_unqualified_without_consuming_capacity():
    """资格失败不消耗容量（2.6 的解耦）。

    如果先扣容量再判资格，排队中的合格用户会输给不合格但先到的人。
    """
    s = store(("a", 5, 0, True))
    refused = allocator.Allocator(s).reserve("public", "r1", qualified=False)
    assert isinstance(refused, allocator.Refused)
    assert refused.reason == "not_qualified"
    assert s.occupations == []


def test_reserve_refuses_when_every_account_is_full():
    s = store(("a", 5, 5, True), ("b", 5, 5, True))
    refused = allocator.Allocator(s).reserve("commercial", "r1", qualified=True)
    assert isinstance(refused, allocator.Refused)
    assert refused.reason == "sold_out"
    assert s.occupations == []


def test_reserve_skips_unhealthy_accounts_even_when_emptiest():
    """不健康的账号哪怕最空也不能被选中。

    `ok` 只有 3 人占用，公共口径下可借 5-3-1=1；`sick` 空着但不可用。
    """
    s = store(("sick", 5, 0, False), ("ok", 5, 3, True))
    lease = allocator.Allocator(s).reserve("public", "r1", qualified=True)
    assert lease.account_id == "ok"


def test_reserve_respects_the_reserve_watermark():
    """R=1：5 座 4 人的账号可借为 0（§3.3）。"""
    s = store(("a", 5, 4, True))
    assert isinstance(allocator.Allocator(s).reserve("public", "r1", qualified=True),
                      allocator.Refused)
    assert isinstance(allocator.Allocator(s, reserve=0).reserve("public", "r1",
                                                                qualified=True),
                      allocator.Lease)


def test_reserve_requires_request_id():
    s = store(("a", 5, 0, True))
    with pytest.raises(ValueError):
        allocator.Allocator(s).reserve("public", "", qualified=True)


def test_release_delegates_to_the_store():
    s = store(("a", 5, 0, True))
    allocator.Allocator(s).release("public-r1")
    assert s.released == ["public-r1"]


def test_seat_ids_come_from_the_store_not_from_the_allocator():
    """席位号必须由 store 分配。

    分配器算出来的号在账本里不存在，而它会被签名进 pass——那是一个查不到
    主人的凭据。
    """
    s = store(("a", 5, 0, True), ("b", 5, 0, True))
    first = allocator.Allocator(s).reserve("commercial", "r1", qualified=True)
    second = allocator.Allocator(s).reserve("commercial", "r2", qualified=True)
    assert first.seat == "c-1" and second.seat == "c-2"
