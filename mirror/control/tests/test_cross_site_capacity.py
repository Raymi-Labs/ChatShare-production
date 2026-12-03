"""跨站容量不变量（账本合并 · M3）。

商业和公益现在共用一份容量，但写入仍是两条路径：商业走 `commerce._choose_on`，
公益走 `allocator`。这组测试钉住的是两者之间的**约定**，而不是某一条路径的实现：

1. 公益占掉的位子，商业必须看得见（否则同一席卖两次，I1）；
2. 商业视图和分配器视图报出来的可借数必须相等（两个数字漂了，运维就会照错的
   那个做决定）；
3. 公益不能把大类的最后一个位子借走（预留水位是"商业来了要有位置"）。
"""
from __future__ import annotations

import pytest

from mirror_control import allocator, clock, commerce, pool_store
from tests.conftest import add_account


def seed(db, account_id="acc-a", policy="shared_5", tier="plus"):
    # 凭据不是这条测试的被测对象，但 `_candidates` 要的是**完整可售**状态：
    # 槽位快照、出口、身份档案都得在，否则它连候选都不会列。
    add_account(db, account_id, tier=tier, purpose="paid")
    db.write_now(lambda c: c.execute(
        "INSERT INTO commerce_inventory(account_id, enrolled_at) VALUES (?,0)", (account_id,)))
    db.write_now(lambda c: c.execute(
        "INSERT INTO commerce_policies(account_id, pool_policy, updated_at) VALUES (?,?,0)",
        (account_id, policy)))


def borrow(db, request_id):
    return db.write_now(lambda c: allocator.Allocator(pool_store.SqliteStore(c)).reserve(
        "public", request_id, qualified=True))


def test_a_public_lease_reduces_the_commercial_number(db, at):
  with clock.frozen(at):
    seed(db)
    before = db.read_now(lambda c: commerce.capacity_on(c, "commercial", "plus", "shared_5", at))
    assert before["available_seats"] == 5
    borrow(db, "r1")
    after = db.read_now(lambda c: commerce.capacity_on(c, "commercial", "plus", "shared_5", at))
    # 公益坐掉一席，商业能卖的少一席。合并之前这里仍是 5——那就是跨站缺口。
    assert after["available_seats"] == 4


def test_commercial_and_the_allocator_report_the_same_borrowable(db, at):
  with clock.frozen(at):
    seed(db)
    seed(db, "acc-b")
    borrow(db, "r1")
    commerce_view = db.read_now(lambda c: commerce.capacity_on(
        c, "commercial", "plus", "shared_5", at))["available_seats"]
    allocator_view = db.read_now(lambda c: allocator.Allocator(
        pool_store.SqliteStore(c)).view("commercial"))["plus:shared_5"].borrowable
    assert commerce_view == allocator_view


def test_public_cannot_borrow_the_last_seat_of_a_category(db, at):
  with clock.frozen(at):
    seed(db)
    # 5 人车全空：公益只能借 4 个，第 5 个留给商业。
    granted = [borrow(db, f"r{i}") for i in range(5)]
    assert sum(isinstance(item, allocator.Lease) for item in granted) == 4
    assert isinstance(granted[-1], allocator.Refused)
    # 留的那一席，商业确实还能卖。
    assert db.read_now(lambda c: commerce.capacity_on(
        c, "commercial", "plus", "shared_5", at))["available_seats"] == 1


def commercial_seat(db, at, account_id, seat_id):
    """直接落一条商业租约。

    `_choose_on` 只挑号和落策略，真正的租约由 `access.create_on` 写；这里要
    模拟"那一席已经卖出去了"，所以直接写账本行。
    """
    def write(c):
        c.execute("INSERT OR IGNORE INTO pb_visitors VALUES (?,?)", (seat_id, at))
        c.execute("INSERT OR IGNORE INTO pb_owners(visitor_hash, account_id) VALUES (?,?)",
                  (seat_id, account_id))
        owner = c.execute("SELECT id FROM pb_owners WHERE visitor_hash=? AND account_id=?",
                          (seat_id, account_id)).fetchone()[0]
        c.execute("INSERT INTO pb_leases(lease_id, owner_id, visitor_hash, account_id, tier,"
                  " created_at, activity_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
                  (seat_id, owner, seat_id, account_id, "plus", at, at, at + 3600))
    db.write_now(write)


def test_commercial_never_sells_into_a_seat_public_already_holds(db, at):
    """4 个公益席位 + 商业那 1 席卖出去之后，再卖就必须售罄。"""
    with clock.frozen(at):
        seed(db)
        for i in range(4):
            assert isinstance(borrow(db, f"r{i}"), allocator.Lease)
        # 商业把水位里那最后一席卖掉。
        commercial_seat(db, at, "acc-a", "c-1")
        assert db.read_now(lambda c: commerce.occupied_on(c, "acc-a", at)) == 5
        with pytest.raises(commerce.SoldOut):
            db.write_now(lambda c: commerce._choose_on(
                c, "plus", "shared_5", at, "commercial", "subject-2"))
