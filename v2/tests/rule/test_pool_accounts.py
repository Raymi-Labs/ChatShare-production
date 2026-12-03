"""账号增删查与导入（方案 4.2 / PRD 08）。"""
import asyncio

import pytest

from chatshare.errors import Conflict, NotFound
from chatshare.pool import accounts, egress
from test_pool_fixtures import NOW, card_of, lifecycle_of, make_account


def run(coro):
    return asyncio.run(coro)


def test_新增的号先是不合格的(db, seed):
    """新导入、还没完成完整检查 → 繁忙（PRD 判定表「其他」行）。"""
    account = run(accounts.add(db, plan_type="plus"))

    assert lifecycle_of(db, account) == "probing"
    card = card_of(db, account)
    assert card["status"] == "busy"
    assert card["reason"] == accounts.IMPORT_REASON
    # 繁忙有时限：24 小时没查通就升级为故障，不会是永远不明不白挂着。
    assert card["downgrade_at"] == NOW + 24 * 3600
    with db.read() as conn:
        assert accounts.assignable(conn, account) is False


def test_导入带凭据(db):
    items = [
        accounts.ImportItem(plan_type="plus", credentials={"sess": "s1", "at": "a1"}),
        accounts.ImportItem(plan_type="pro", credentials={"rt": "r2"}, note="旧系统搬来"),
    ]
    created = run(accounts.import_many(db, items))

    assert len(created) == 2
    assert run(accounts.credentials_of(db, created[0])) == {"sess": "s1", "at": "a1"}
    assert run(accounts.credentials_of(db, created[1])) == {"rt": "r2"}
    assert run(accounts.plan_of(db, created[1])) == "pro"
    assert run(accounts.get(db, created[1])).note == "旧系统搬来"


def test_凭据轮换只留最新一份(db, seed):
    account = seed()
    run(accounts.put_credential(db, account, "sess", "old"))
    run(accounts.put_credential(db, account, "sess", "new"))

    assert run(accounts.credentials_of(db, account)) == {"sess": "new"}
    # 旧行留着但标了退休（方案 2.4：凭据只是访问材料，轮换即新增一行）。
    retired = [r for r in _rows(db, "SELECT * FROM account_credentials WHERE account_id=?",
                               (account,)) if r["retired_at"] is not None]
    assert len(retired) == 1


def test_完整检查通过后才能分配(db, seed):
    account = seed()
    run(accounts.mark_checked(db, account))
    with db.read() as conn:
        assert accounts.assignable(conn, account) is True


def test_状态卡故障时不算可分配(db):
    """健康三态的家在状态卡：生命周期正常也不等于能分配。"""
    account = make_account(db, account_id="a_x", lifecycle="normal", health="fault")
    with db.read() as conn:
        assert accounts.assignable(conn, account) is False


def test_一个出口最多三个号(db):
    egress_id = run(egress.ensure(db, "http://1.2.3.4:1080"))
    for _ in range(3):
        run(accounts.add(db, plan_type="plus", egress_id=egress_id))

    with pytest.raises(Conflict, match="出口已满"):
        run(accounts.add(db, plan_type="plus", egress_id=egress_id))


def test_手动下线按故障流程走(db, seed):
    account = seed()
    run(accounts.disable(db, account, "号被风控盯上了"))

    assert lifecycle_of(db, account) == "disabled"
    card = card_of(db, account)
    assert card["status"] == "fault"
    assert card["reason"].startswith("人工下线：")

    # 恢复只清「下线」标记，能不能用由下一次检查给证据。
    run(accounts.enable(db, account))
    assert lifecycle_of(db, account) == "normal"
    assert card_of(db, account)["status"] == "fault"
    with pytest.raises(Conflict):
        run(accounts.enable(db, account))


def test_查不存在的号(db):
    with pytest.raises(NotFound):
        run(accounts.get(db, "a_nope"))
    with pytest.raises(NotFound):
        run(accounts.health_of(db, "a_nope"))


def test_档位与出口查询(db, seed):
    account = seed(egress="g_e1", url="http://9.9.9.9:1080")
    assert run(accounts.plan_of(db, account)) == "plus"
    assert run(accounts.egress_of(db, account)) == "g_e1"
    run(accounts.set_plan(db, account, "free"))
    assert run(accounts.plan_of(db, account)) == "free"


def test_列出账号可以按出口与档位筛(db):
    run(egress.ensure(db, "http://5.5.5.5:1080"))
    egress_id = run(egress.list_all(db))[0].egress_id
    make_account(db, account_id="a_1", plan="plus", egress_id=egress_id)
    make_account(db, account_id="a_2", plan="pro", egress_id=egress_id)

    assert [a.account_id for a in run(accounts.list_accounts(db, egress_id=egress_id))] == ["a_1", "a_2"]
    assert [a.account_id for a in run(accounts.list_accounts(db, plan_type="pro"))] == ["a_2"]


def _rows(db, sql, args=()):
    with db.read() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
