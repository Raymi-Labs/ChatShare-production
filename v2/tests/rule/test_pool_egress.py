"""出口管理：容量、迁移节流、重排（方案 4.7 / PRD Q71）。"""
import asyncio

import pytest

from chatshare import clock
from chatshare.errors import Conflict, NotFound
from chatshare.pool import accounts, egress
from test_pool_fixtures import NOW, make_account, rows


def run(coro):
    return asyncio.run(coro)


def _two_egresses(db):
    a = make_account(db, account_id="a_1", egress_id="g_a", url="http://a:1")
    b = make_account(db, account_id="a_2", egress_id="g_b", url="http://b:1")
    return a, b


def test_登记出口是幂等的(db):
    first = run(egress.ensure(db, "http://1.1.1.1:1080", label="住宅A"))
    again = run(egress.ensure(db, "http://1.1.1.1:1080"))
    assert first == again
    assert run(egress.get(db, first)).max_accounts == 3


def test_迁移要留痕并且只动绑定(db):
    account, _ = _two_egresses(db)
    run(egress.migrate(db, account, to_egress_id="g_b", reason="出口不通"))

    assert run(accounts.egress_of(db, account)) == "g_b"
    events = rows(db, "SELECT * FROM health_events WHERE account_id=? AND kind='egress'", (account,))
    assert len(events) == 1 and events[0]["verdict"] == "ok"
    assert "g_a -> g_b" in events[0]["detail"]
    # last_migrated_at 记的是「这个出口最近一次涉及迁移」，两个出口都该更新。
    assert run(egress.get(db, "g_a")).last_migrated_at == NOW
    assert run(egress.get(db, "g_b")).last_migrated_at == NOW


def test_每个号每天最多迁一次(db):
    account, _ = _two_egresses(db)
    make_account(db, account_id="a_3", egress_id="g_c", url="http://c:1")
    run(egress.migrate(db, account, to_egress_id="g_b", reason="出口不通"))

    with pytest.raises(Conflict, match="今天已经迁过"):
        run(egress.migrate(db, account, to_egress_id="g_c", reason="出口不通"))

    clock.advance(clock.DAY)
    run(egress.migrate(db, account, to_egress_id="g_c", reason="出口不通"))
    assert run(accounts.egress_of(db, account)) == "g_c"


def test_迁到满的或坏的出口都不行(db):
    account, _ = _two_egresses(db)
    for i in range(2):  # g_b 总共 3 个号（a_2 + 这两个）
        make_account(db, account_id=f"a_b{i}", egress_id="g_b", url=f"http://b{i}:1")

    with pytest.raises(Conflict, match="出口已满"):
        run(egress.migrate(db, account, to_egress_id="g_b", reason="出口不通"))

    run(egress.set_state(db, "g_b", egress.STATE_DEGRADED))
    make_account(db, account_id="a_d", egress_id="g_d", url="http://d:1")
    with pytest.raises(Conflict, match="不是健康状态"):
        run(egress.migrate(db, account, to_egress_id="g_b", reason="出口不通"))

    with pytest.raises(NotFound):
        run(egress.migrate(db, account, to_egress_id="g_zzz", reason="出口不通"))


def test_出口坏了把号挪走(db):
    """PRD 判定表「出口」行：绑定出口不通 → 迁移到健康出口。"""
    for i in range(3):
        make_account(db, account_id=f"a_down{i}", egress_id="g_down", url="http://down:1")
    make_account(db, account_id="a_free1", egress_id="g_free", url="http://free:1")
    make_account(db, account_id="a_free2", egress_id="g_free2", url="http://free2:1")

    moved = run(egress.migrate_off(db, "g_down", reason="出口连不上"))

    assert sorted(moved) == ["a_down0", "a_down1", "a_down2"]
    assert run(egress.get(db, "g_down")).state == egress.STATE_DOWN
    for account in moved:
        assert run(accounts.egress_of(db, account)).startswith("g_free")


def test_没空位时挪不动的留在原地(db):
    """迁不动的留在原处并如实返回，由运维处理（不假装迁成功了）。"""
    for i in range(4):
        make_account(db, account_id=f"a_down{i}", egress_id="g_down", url="http://down:1")
    make_account(db, account_id="a_only", egress_id="g_only", url="http://only:1")

    moved = run(egress.migrate_off(db, "g_down", reason="出口连不上"))

    assert len(moved) == 2       # g_only 只有一个号，还空两个位置
    assert len(run(egress.accounts_on(db, "g_down"))) == 2
    assert len(run(egress.accounts_on(db, "g_only"))) == 3


def test_重排把超容出口的号摊到空闲出口(db):
    for i in range(5):
        make_account(db, account_id=f"a_crowd{i}", egress_id="g_crowd", url="http://crowd:1",
                     created_at=NOW + i)
    make_account(db, account_id="a_room1", egress_id="g_room1", url="http://room1:1")
    make_account(db, account_id="a_room2", egress_id="g_room2", url="http://room2:1")

    moved = run(egress.rebalance(db))

    assert len(moved) == 2
    assert len(run(egress.accounts_on(db, "g_crowd"))) == 3
    # 先迁最新绑上去的号：它们在旧 IP 上的历史最短。
    assert set(moved) == {"a_crowd4", "a_crowd3"}


def test_重排也要守每天一次(db):
    for i in range(4):
        make_account(db, account_id=f"a_crowd{i}", egress_id="g_crowd", url="http://crowd:1")
    make_account(db, account_id="a_room1", egress_id="g_room1", url="http://room1:1")
    run(egress.migrate(db, "a_crowd3", to_egress_id="g_room1", reason="手工整理"))

    moved = run(egress.rebalance(db))

    assert moved == []  # a_crowd3 今天迁过了，剩下的没地方去
