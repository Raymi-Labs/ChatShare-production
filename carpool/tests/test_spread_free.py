"""把暂停的免费车上的人，摊到活着的免费车上。

这一条链的每一步都在改**真人**的席位，而它跑起来只有一句「已搬 107 人」——
所以这里钉的是三个能在事后看出来的性质：搬过去之后人确实在活车上、旧席位
报得出来（镜像要拿它清内容）、以及**不带 `--apply` 时一个字节都不写**。
"""
from __future__ import annotations

import sqlite3

import pytest

from carpool import entitlements, free, ids, spread_free
from tests.conftest import add_account, make_user

LIVE = "free-live"
DEAD = "free-dead"
AT = 1767225600


@pytest.fixture
def pond(db):
    """一辆活着的免费车 + 一辆暂停的免费车。

    「暂停」是这一条的全部前提：`_stranded_on` 挑的就是 `status <> 'active'`
    的车。第一版两个号都是 active，于是名单恒为空、三条测试全绿——
    那不是通过，是**什么都没验**（`assert moves` 那条就是为这个写的）。
    """
    add_account(db, LIVE, tier="free", purpose="free")
    add_account(db, DEAD, tier="free", purpose="free", status="paused")
    return db


def _place(db, email: str, account_id: str, seat: str) -> str:
    """把一个免费乘客**直接放到指定的车上**（模拟迁移留下的那种坐法）。

    走 `free.claim_on` 是分不到那辆暂停的车的（它不在候选里），
    所以这里照迁移的做法写绑定。

    **建用户要在写事务外面**：`make_user` 自己开一个写事务，套在里面就是
    「transaction within a transaction」——`db.py` 的注释里写着这个坑。
    """
    uid = make_user(db, email)

    def job(conn):
        order_id = ids.order()
        conn.execute(
            """INSERT INTO orders(order_id, user_id, offer_id, kind, entitlement_id,
                                  tier, seats, days, amount_minor, status, provider,
                                  created_at, paid_at)
               VALUES (?,?,(SELECT offer_id FROM offers ORDER BY price_minor LIMIT 1),
                       'purchase',NULL,'free',?,?,0,'paid','free',?,?)""",
            (order_id, uid, free.FREE_SEATS, free.FREE_DAYS, AT, AT))
        ent = entitlements.open_on(conn, uid, "free", free.FREE_SEATS, order_id, AT)
        conn.execute(
            """INSERT INTO seat_bindings(entitlement_id, seat, state, reason,
                                         assigned_at, account_id, vehicle)
               VALUES (?,?,'active','migrated',?,?,?)""",
            (ent.entitlement_id, seat, AT, account_id, free.FREE_SEATS))
        return ent.entitlement_id
    return db.write_now(job)


def test_摊平把暂停车上的人搬到活车上(pond):
    db = pond
    _place(db, "p1@example.com", DEAD, "seat-3")
    _place(db, "p2@example.com", DEAD, "seat-4")
    # **活车上的人不许被碰。** 名单只该有暂停车上的人——少了这一条，
    # 「不筛 status」这个错误会让所有人的席位都被重排一遍，而测试照样绿。
    _place(db, "live@example.com", LIVE, "seat-7")

    moves = db.write_now(lambda conn: spread_free.spread_on(conn))
    assert len(moves) == 2
    for move in moves:
        assert move["was"].startswith(DEAD[:12])
        assert move["now"].startswith(LIVE[:12]), "搬到活车上才算数"
    where = db.read_now(lambda conn: sorted(
        (r["account_id"], r["seat"]) for r in conn.execute(
            "SELECT account_id, seat FROM seat_bindings WHERE state='active'")))
    assert where == sorted([(LIVE, "seat-7"), (LIVE, "seat-1"), (LIVE, "seat-2")]), where


def test_旧席位要报得出来_镜像拿它清内容(pond):
    """**漏了这一步，下一个拿到那个位子的人就会看到前一个人的对话。**

    所以旧席位必须是这一趟的返回值之一，而不是「调用方自己再查一次」——
    再查一次拿到的是搬完之后的库，那时候旧行已经没了。
    """
    db = pond
    _place(db, "p3@example.com", DEAD, "seat-2")
    moves = db.write_now(lambda conn: spread_free.spread_on(conn))
    assert spread_free.released_of(moves) == [(DEAD, "seat-2")]


def test_不带_apply_时一个字节都不写(pond):
    """计划那一趟是**真的搬了一遍再回滚**（这样规划走的就是产品自己那条路，
    而不是另写一份「挑哪辆车」）。回滚没生效的话，看计划就等于把事做了。
    """
    db = pond
    _place(db, "p4@example.com", DEAD, "seat-1")
    before = db.read_now(_rows)

    conn = sqlite3.connect(str(db.path), timeout=10)
    # **行工厂也要照 `Db` 那份设上**：`_stranded_on` 按列名取值，
    # 没有它就是一个 tuple，报的是「tuple indices must be integers」——
    # 看起来像代码写错了，其实是测试自己少设了一行。
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN")
    conn.execute("PRAGMA defer_foreign_keys=ON")
    moves = spread_free.spread_on(conn)
    assert moves, "空跑一遍也得有东西可搬，否则这条测试什么也没验"
    conn.execute("ROLLBACK")
    conn.close()

    assert db.read_now(_rows) == before, "回滚之后库里的席位不该变"


def _rows(conn):
    return [dict(r) for r in conn.execute(
        "SELECT account_id, seat, state FROM seat_bindings ORDER BY id")]


def test_没有要搬的人时名单是空的(db):
    """没有要搬的人时不能说「已搬 0 人」——那听起来像做了一件事。"""
    assert db.read_now(spread_free._stranded_on) == []
