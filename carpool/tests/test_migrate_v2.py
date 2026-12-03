"""V2 → V3 的搬运：计划、对账、以及真的搬。

这一份的价值全在 `reconcile` 上：搬完之后**重算出来的到期时间必须和 V2 那个
一样**。对不上的人不会当场报错——他们会到期那天突然发现票没了，而那可能
是几周以后，中间隔着一堆别的改动。

所以这里造几个形状不同的 V2 用户：有完整订单的、只有到期时间没订单的、
补过时的、续过费的、已经注销的。每一种都要能搬对。
"""
from __future__ import annotations

import sqlite3

import pytest

from carpool import clock, migrate_v2, offers
from carpool.db import Db

DAY = clock.DAY
NOW = 1767225600

# V2 那几张表的形状（只列迁移用得到的那几列，但类型和约束照抄）。
V2_SCHEMA = """
CREATE TABLE users (
  user_id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active', pw_version INTEGER NOT NULL DEFAULT 1,
  trial_source TEXT, created_at INTEGER NOT NULL, deleted_at INTEGER);
CREATE TABLE offers (offer_id TEXT PRIMARY KEY, tier TEXT, vehicle INTEGER, days INTEGER,
  price_minor INTEGER);
CREATE TABLE orders (
  order_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, offer_id TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'purchase', entitlement_id TEXT, tier TEXT NOT NULL,
  vehicle INTEGER NOT NULL, days INTEGER NOT NULL, amount_minor INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', provider TEXT NOT NULL DEFAULT '',
  provider_txn TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL,
  paid_at INTEGER, closed_at INTEGER, hold_account_id TEXT);
CREATE TABLE entitlements (
  entitlement_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, tier TEXT NOT NULL,
  vehicle INTEGER NOT NULL, source_order_id TEXT, starts_at INTEGER NOT NULL,
  ends_at INTEGER NOT NULL, retained_until INTEGER NOT NULL DEFAULT 0,
  home_account_id TEXT, state TEXT NOT NULL DEFAULT 'active',
  created_at INTEGER NOT NULL);
CREATE TABLE seats (
  id INTEGER PRIMARY KEY AUTOINCREMENT, entitlement_id TEXT NOT NULL,
  account_id TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL,
  prev_seat_id INTEGER, assigned_at INTEGER NOT NULL, released_at INTEGER);
CREATE TABLE free_mounts (
  user_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, mounted_at INTEGER NOT NULL);
CREATE TABLE compensations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, entitlement_id TEXT NOT NULL,
  seconds INTEGER NOT NULL, reason TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'system', at INTEGER NOT NULL);
"""


def _v2(path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(V2_SCHEMA)
    return conn


def _user(conn, user_id, email, status="active", deleted_at=None):
    conn.execute("INSERT INTO users(user_id, email, password_hash, status, created_at,"
                 " deleted_at) VALUES (?,?,?,'pw1234',?,?)"
                 if False else
                 "INSERT INTO users(user_id, email, password_hash, status, created_at,"
                 " deleted_at) VALUES (?,?,?,?,?,?)",
                 (user_id, email, "pbkdf2_sha256$100000$aa$bb", status, 1, deleted_at))


def _ent(conn, ent_id, user_id, tier="plus", vehicle=3, days=30, paid_at=1_700_000_000,
         extra_comp=0):
    ends = paid_at + days * DAY + extra_comp
    conn.execute("INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle,"
                 " starts_at, ends_at, state, created_at)"
                 " VALUES (?,?,?,?,?,?,'active',?)",
                 (ent_id, user_id, tier, vehicle, paid_at, ends, paid_at))
    conn.execute("INSERT INTO orders(order_id, user_id, offer_id, entitlement_id, tier,"
                 " vehicle, days, amount_minor, status, paid_at, created_at)"
                 " VALUES (?,?,?,?,?,?,?,3100,'paid',?,?)",
                 (f"o_{ent_id}", user_id, offers.offer_id_of(tier, vehicle, days),
                  ent_id, tier, vehicle, days, paid_at, paid_at))
    return ends


# ---------------------------------------------------------------- 对账


def test_有完整订单的人搬完之后到期时间一模一样(tmp_path):
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    want = _ent(conn, "e_1", "u_1", days=30)
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    total, problems = migrate_v2.reconcile(found)
    assert (total, problems) == (1, [])
    assert migrate_v2.replay_ends(
        migrate_v2.user_plan(found, "u_1")[0]["orders"], 0) == want


def test_没有订单的人靠合成一笔复现原到期时间(tmp_path):
    """更早的导入、手工开的票：V2 只有到期时间，没有订单。

    合成的订单必须让重算**正好**落回那个值——差一秒都不行，
    因为对账就是逐秒比的。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    ends = 1_700_000_000 + 90 * DAY
    conn.execute("INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle,"
                 " starts_at, ends_at, state, created_at)"
                 " VALUES ('e_1','u_1','plus',3,?,?,  'active',?)",
                 (1_700_000_000, ends, 1_700_000_000))
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    _total, problems = migrate_v2.reconcile(found)
    assert problems == []
    plan = migrate_v2.user_plan(found, "u_1")[0]
    assert plan["orders"][0]["synthesized"] is True
    assert plan["orders"][0]["days"] == 90, "保留期要按原来买的那一档算"
    assert migrate_v2.replay_ends(plan["orders"], 0) == ends
    # 付款时间必须**从到期时间倒推**，不是照抄开始时间。这一条要单拎出来说：
    # 上面这个例子里 `starts_at` 正好等于 `ends_at - 90 天`，所以抄开始时间
    # 也能对上——变异测试就是这么告诉我们的（把倒推换成 starts_at，测试还是绿的）。
    assert plan["orders"][0]["paid_at"] == ends - 90 * DAY


def test_开始时间到到期时间不是整天的倍数时也能对上(tmp_path):
    """V2 里有人被手动调过到期时间（补时、手工开票），`starts_at` 和
    `ends_at` 之间就不是一个整天数。

    这时「照抄开始时间」会算出一个**差好几天的到期时间**，而用户会在那天
    突然发现票没了。所以合成的付款时间只能从 `ends_at` 倒推。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    starts = 1_700_000_000
    ends = starts + 45 * DAY            # 45 天：不在 7/30/90 里
    conn.execute("INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle,"
                 " starts_at, ends_at, state, created_at)"
                 " VALUES ('e_1','u_1','plus',3,?,?,'active',?)",
                 (starts, ends, starts))
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    _total, problems = migrate_v2.reconcile(found)
    assert problems == []
    plan = migrate_v2.user_plan(found, "u_1")[0]
    assert plan["orders"][0]["paid_at"] != starts, "抄了开始时间"
    assert migrate_v2.replay_ends(plan["orders"], 0) == ends

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    migrate_v2.apply_to(target, found, log=lambda *_: None)
    from carpool import entitlements
    assert target.read_now(lambda c: entitlements.get_on(c, "e_1")).ends_at == ends
    target.close()


def test_补时算进对账里(tmp_path):
    """V2 的补时是它 `ends_at` 的一部分。不搬它，搬完的票就少几天。

    **必须在库里验**，不能只验计划：对账用的是 V2 那边的补时（它就是那个
    事实的来源），而「搬过去之后 V3 重算出来的值」是另一件事——变异测试
    抓到过这一点：把补时那一整个循环去掉，只验计划的测试照样绿。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    want = _ent(conn, "e_1", "u_1", extra_comp=3 * DAY)
    conn.execute("INSERT INTO compensations(entitlement_id, seconds, reason, detail, at)"
                 " VALUES ('e_1', ?, 'fault', '上游故障补偿', 1)", (3 * DAY,))
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    _total, problems = migrate_v2.reconcile(found)
    assert problems == []

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    migrate_v2.apply_to(target, found, log=lambda *_: None)

    from carpool import entitlements
    moved = target.read_now(lambda c: entitlements.get_on(c, "e_1"))
    assert moved.ends_at == want, "补时没跟着搬过来"
    target.close()


def test_对账抓得住一个被改坏了的到期时间(tmp_path):
    """对账必须会**说不**：把 V2 的 `ends_at` 改掉一格，报告里就要有人。"""
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    _ent(conn, "e_1", "u_1", days=30)
    conn.execute("UPDATE entitlements SET ends_at = ends_at + 777")
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    total, problems = migrate_v2.reconcile(found)
    assert total == 1 and len(problems) == 1
    assert "差 -777 秒" in problems[0]


def test_续过费的人两笔订单都算(tmp_path):
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    first = _ent(conn, "e_1", "u_1", days=30, paid_at=NOW)
    second_paid = NOW + 10 * DAY
    want = first + 30 * DAY
    conn.execute("INSERT INTO orders(order_id, user_id, offer_id, entitlement_id, kind,"
                 " tier, vehicle, days, amount_minor, status, paid_at, created_at)"
                 " VALUES ('o_2','u_1',?, 'e_1','renewal','plus',3,30,3100,'paid',?,?)",
                 (offers.offer_id_of("plus", 3, 30), second_paid, second_paid))
    conn.execute("UPDATE entitlements SET ends_at=?", (want,))
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    _total, problems = migrate_v2.reconcile(found)
    assert problems == []
    assert migrate_v2.replay_ends(
        migrate_v2.user_plan(found, "u_1")[0]["orders"], 0) == want


def test_注销过的人不搬(tmp_path):
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "gone@example.com", deleted_at=1)
    _user(conn, "u_2", "here@example.com")
    _ent(conn, "e_2", "u_2")
    conn.commit()
    conn.close()

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    found = migrate_v2.plan(source)
    counts = migrate_v2.apply_to(target, found, log=lambda *_: None)

    assert counts["skipped"] == 1
    from carpool import users
    assert target.read_now(lambda c: users.by_email_on(c, "gone@example.com")) is None
    assert target.read_now(lambda c: users.by_email_on(c, "here@example.com")) is not None
    target.close()


# ---------------------------------------------------------------- 真的搬


def test_搬完之后重算出来的到期时间和V2一致(tmp_path):
    """端到端：搬完**在 V3 库里**重算一遍，和 V2 的值比。

    上面那些测的是计划（不碰库）；这一条测的是写进去之后——**缓存是从流水
    重算出来的**，所以它和 V2 一致才是真的搬对了。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    want = _ent(conn, "e_1", "u_1", days=90)
    conn.execute("INSERT INTO seats(entitlement_id, account_id, state, reason,"
                 " assigned_at) VALUES ('e_1','acc-1','active','assign',1)")
    conn.commit()
    conn.close()

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    counts = migrate_v2.apply_to(target, migrate_v2.plan(source), log=lambda *_: None)
    assert counts == {"users": 1, "entitlements": 1, "orders": 1, "seats": 1,
                      "skipped": 0, "free": 0, "free_skipped": 0,
                      "free_blocked": 0, "free_blocked_detail": [],
                      "pending_deletion": 0}

    from carpool import entitlements, seats
    ent = target.read_now(lambda c: entitlements.get_on(c, "e_1"))
    assert ent.ends_at == want
    assert ent.retained_until == want + 6 * DAY, "90 天卡留 6 天"
    seat = target.read_now(lambda c: seats.seat_on(c, "e_1"))
    assert seat.account_id == "acc-1" and seat.seat == "seat-1"
    target.close()


def test_同一个号上的两个人拿到不同的席位号(tmp_path):
    """V2 没有席位号，所以号码是**数出来的**：同号上第 1 个 seat-1、第 2 个 seat-2。

    数错的话两个人会坐在同一个席位上，而那意味着他们互相看得见对方的对话。
    这里的唯一索引会挡住，但挡住之后迁移就失败了——所以要数对。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    for n in (1, 2):
        _user(conn, f"u_{n}", f"u{n}@example.com")
        _ent(conn, f"e_{n}", f"u_{n}")
        conn.execute("INSERT INTO seats(entitlement_id, account_id, state, reason,"
                     " assigned_at) VALUES (?,'acc-1','active','assign',?)",
                     (f"e_{n}", n))
    conn.commit()
    conn.close()

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    migrate_v2.apply_to(target, migrate_v2.plan(source), log=lambda *_: None)

    from carpool import seats
    assert target.read_now(lambda c: seats.seat_of(c, "e_1")) == "seat-1"
    assert target.read_now(lambda c: seats.seat_of(c, "e_2")) == "seat-2"
    target.close()


def test_搬完之后的票能用_能续(tmp_path):
    """搬完的人要能**续费**：那是 `entitlements.find_on` 找得到这张票，
    而它靠 tier + 席位数配对。这一条是「搬完是个活人」的意思。"""
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    _ent(conn, "e_1", "u_1", days=30, paid_at=NOW)
    conn.commit()
    conn.close()

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    migrate_v2.apply_to(target, migrate_v2.plan(source), log=lambda *_: None)

    from carpool import entitlements
    found = target.read_now(lambda c: entitlements.find_on(c, "u_1", "plus", 3))
    assert found is not None and found.entitlement_id == "e_1"
    target.close()


# ---------------------------------------------------------------- 结转补时


def test_重算对不上的票靠结转补时对齐(tmp_path):
    """V2 的 `ends_at` 是**当初写死的那个值**，而它的订单+补时加起来不一定
    等于它。实测两个真实付费用户的票各差 3 天：V2 的补时台账里那条说明写着
    「另追补首购 3 天」，可那 3 天在库里没有任何一行数字记着。

    搬的时候不能猜（猜出来的东西没法审计），要把差额**记成一条结转补时**——
    这正是 V2 自己从 V1 搬过来时用的办法。这样最终的到期时间和 V2 逐秒一致，
    而且后台台账上看得见它为什么在那儿。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    # 订单写的是 30 天，V2 的到期时间却是 33 天——差的那 3 天只存在于现实里。
    want = _ent(conn, "e_1", "u_1", days=30, extra_comp=3 * DAY)
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    total, deviations = migrate_v2.reconcile(found)
    assert total == 1
    assert len(deviations) == 1, "对不上就必须说出来，不能四舍五入掉"
    # 报告里要能读出「差多少」和「差在哪一边」：259200 = 3 天，负号说明
    # 重算出来比 V2 短——结转补时补的就是它。
    assert "259200" in deviations[0] and "-259200" in deviations[0]

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    migrate_v2.apply_to(target, found, log=lambda *_: None)

    got = target.read_now(lambda c: c.execute(
        "SELECT ends_at FROM entitlements WHERE entitlement_id='e_1'"
    ).fetchone()[0])
    assert got == want, "搬完的到期时间要和 V2 一模一样"

    rows = target.read_now(lambda c: [tuple(r) for r in c.execute(
        "SELECT seconds, reason, operator FROM compensations"
        " WHERE entitlement_id='e_1'")])
    assert len(rows) == 1, f"该正好记一条结转，实际 {len(rows)} 条"
    seconds, reason, operator = rows[0]
    assert seconds == 3 * DAY
    assert operator == "migration:v2"
    assert "结转" in reason and "86400" not in reason, \
        "说明里要写清是结转，而且别拿秒数当说明"
    target.close()


def test_订单本身对得上的票不记结转(tmp_path):
    """结转是**例外**，不是常规步骤。对得上的票要是也记一条，台账上就会
    多出一堆 0 秒的记录，而真正需要看的那几条会淹在里面。"""
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    _ent(conn, "e_1", "u_1", days=30)
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    assert migrate_v2.reconcile(found)[1] == []
    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    migrate_v2.apply_to(target, found, log=lambda *_: None)
    assert target.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM compensations").fetchone()[0]) == 0
    target.close()


def test_搬完从写出来的库里读回来对账(tmp_path):
    """`reconcile` 算的是「按这份计划应该得到什么」，这里读的是
    「**库里真的是什么**」。少了这一步，`apply_to` 里任何一个写错的字段
    都不会被发现，而对账会照过。"""
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    want = _ent(conn, "e_1", "u_1", days=30)
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    migrate_v2.apply_to(target, found, log=lambda *_: None)

    seen, bad = migrate_v2.verify_target(target, found)
    assert (seen, bad) == (1, [])

    # 有人在库里把到期时间改坏一天 → 必须报出来（这一条是这条检查的存在理由）
    target.write_now(lambda c: c.execute(
        "UPDATE entitlements SET ends_at = ends_at - 86400"))
    seen, bad = migrate_v2.verify_target(target, found)
    assert len(bad) == 1
    assert "库里是" in bad[0] and str(want) in bad[0]
    target.close()


# ---------------------------------------------------------------- 免费车队


def _mount(conn, user_id, account_id, at):
    conn.execute("INSERT INTO free_mounts(user_id, account_id, mounted_at)"
                 " VALUES (?,?,?)", (user_id, account_id, at))


def test_免费用户按原顺序搬回原来的号(tmp_path):
    """位子号按 V2 的 `mounted_at` 顺序编。

    **不是为了让数据好看**：`conversations` 按「号 + 位子」归属，所以同一个号上
    换了编号顺序，等于把两个人的历史对调——而页面上一切正常，只有当事人会
    发现「我的对话怎么是别人的」。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    for index, (user, at) in enumerate((("u_b", 300), ("u_a", 100), ("u_c", 200))):
        _user(conn, user, f"{user}@example.com")
        _mount(conn, user, "acc-free", at)
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    planned, over = migrate_v2.free_plan(found, seats_per_car=14)
    assert over == []
    # 按 mounted_at：u_a(100) → seat-1，u_c(200) → seat-2，u_b(300) → seat-3
    assert [(p["user_id"], p["seat"]) for p in planned] == [
        ("u_a", "seat-1"), ("u_c", "seat-2"), ("u_b", "seat-3")]

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    counts = migrate_v2.apply_to(target, found, log=lambda *_: None)
    assert counts["free"] == 3

    assert migrate_v2.verify_free(target, found, seats_per_car=14) == []
    seats = target.read_now(lambda c: {r["user_id"]: (r["account_id"], r["seat"])
                                       for r in c.execute(
        """SELECT e.user_id, b.account_id, b.seat FROM entitlements e
           JOIN seat_bindings b ON b.entitlement_id=e.entitlement_id
           WHERE e.tier='free'""")})
    assert seats["u_a"] == ("acc-free", "seat-1")
    assert seats["u_b"] == ("acc-free", "seat-3")
    target.close()


def test_免费票是真的票_金额为零天数为长期(tmp_path):
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_a", "a@example.com")
    # 用真实量级的时间戳：免费票的到期时间是从 `mounted_at` 起算的十年，
    # 拿 1970 年的数字当挂载时间，这张票当然已经过期了（那不是 bug）。
    _mount(conn, "u_a", "acc-free", NOW - 30 * DAY)
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    migrate_v2.apply_to(target, found, log=lambda *_: None)

    row = target.read_now(lambda c: dict(c.execute(
        """SELECT o.amount_minor, o.days, o.provider, o.tier, e.seats, e.state,
                  e.ends_at
           FROM orders o JOIN entitlements e ON e.entitlement_id=o.entitlement_id
           WHERE e.tier='free'""").fetchone()))
    assert row["amount_minor"] == 0 and row["provider"] == "free"
    assert row["days"] == 3650, "免费席位不是一条特例，是一张天数很长的普通票"
    assert row["seats"] == 14
    assert row["state"] == "active", "十年之内一直是 active"
    assert row["ends_at"] == NOW - 30 * DAY + 3650 * DAY, "到期时间照样从流水重算"
    target.close()


def test_已经有付费票的人不再给免费席位(tmp_path):
    """免费车队是稀缺的共享资源，而位子是有限的。V2 里既买过票又挂着免费位子
    的人，搬过来只留付费那一张。"""
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_paid", "a@example.com")
    _ent(conn, "e_1", "u_paid", days=30)
    _mount(conn, "u_paid", "acc-free", NOW - 30 * DAY)
    _user(conn, "u_free", "b@example.com")
    _mount(conn, "u_free", "acc-free", NOW - 20 * DAY)
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    counts = migrate_v2.apply_to(target, found, log=lambda *_: None)

    assert counts["free"] == 1 and counts["free_skipped"] == 1
    tiers = target.read_now(lambda c: {r["user_id"]: r["tier"] for r in c.execute(
        "SELECT user_id, tier FROM entitlements")})
    assert tiers == {"u_paid": "plus", "u_free": "free"}
    target.close()


def test_一个号上超过上限的人要被报出来(tmp_path):
    """装不下的时候**要说出来**，不能悄悄少搬几个人——那些人在切换当天会
    发现自己是那个没位子的。V2 一辆车上最多塞过 14 个人，所以上限按 14 定；
    真超过 14 的号（如果有）必须让人看见。"""
    source = tmp_path / "v2.db"
    conn = _v2(source)
    for index in range(15):
        _user(conn, f"u{index}", f"u{index}@example.com")
        _mount(conn, f"u{index}", "acc-free", 100 + index)
    conn.commit()
    conn.close()

    found = migrate_v2.plan(source)
    planned, over = migrate_v2.free_plan(found, seats_per_car=14)
    assert len(planned) == 15, "计划里一个都不能少"
    assert len(over) == 1 and "第 15 个人装不下" in over[0]


# ---------------------------------------------------------------- 可重跑


def test_同一份V2库跑两遍_结果一模一样(tmp_path):
    """**迁移必须可以重跑。** 切换那天是「停 V2 → 导出 → 迁移」，中间出任何岔子
    （对账不过、半路中断、要再取一次库）第二次跑都得安全。

    随机 id 在这里有害：重跑会给同一张票**再插一笔订单**，而到期时间是从订单
    流水重算的——天数直接翻倍；补时同理，台账上多出重复行。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com")
    _ent(conn, "e_1", "u_1", days=30, extra_comp=3 * DAY)     # 要结转的那张
    conn.execute("INSERT INTO compensations(entitlement_id, seconds, reason, detail,"
                 " actor, at) VALUES ('e_1', 600, 'manual', '补 10 分钟', 'ops', 1)")
    _user(conn, "u_2", "b@example.com")                        # 只有票、没有订单
    conn.execute("INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle,"
                 " starts_at, ends_at, state, created_at)"
                 " VALUES ('e_2','u_2','plus',3,?,?, 'active',?)",
                 (NOW - 30 * DAY, NOW + 5 * DAY, NOW - 30 * DAY))
    _mount(conn, "u_3", "acc-free", NOW - 20 * DAY) if False else None
    conn.commit()
    conn.close()

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    found = migrate_v2.plan(source)
    first = migrate_v2.apply_to(target, found, log=lambda *_: None)

    def snapshot():
        return target.read_now(lambda c: {
            table: c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("orders", "entitlements", "seat_bindings", "compensations")})

    def ends():
        return target.read_now(lambda c: sorted(
            (r["entitlement_id"], r["ends_at"]) for r in c.execute(
                "SELECT entitlement_id, ends_at FROM entitlements")))

    before, before_ends = snapshot(), ends()

    second = migrate_v2.apply_to(target, found, log=lambda *_: None)

    assert snapshot() == before, "重跑不该多出任何行"
    assert ends() == before_ends, "重跑不该改变任何一张票的到期时间"
    assert first["orders"] == second["orders"]  # 计数是「搬了多少次」，不是行数
    target.close()


def test_免费票的id由用户派生_重跑不翻倍(tmp_path):
    """免费票同样要可重跑：一人一张，id 由 user_id 派生。"""
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_a", "a@example.com")
    _mount(conn, "u_a", "acc-free", NOW - 30 * DAY)
    conn.commit()
    conn.close()

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    found = migrate_v2.plan(source)
    migrate_v2.apply_to(target, found, log=lambda *_: None)
    migrate_v2.apply_to(target, found, log=lambda *_: None)

    assert target.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM entitlements WHERE tier='free'").fetchone()[0]) == 1
    assert target.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM orders WHERE provider='free'").fetchone()[0]) == 1
    assert migrate_v2.verify_free(target, found, seats_per_car=14) == []
    target.close()


# ------------------------------------------------- 位子被占：`INSERT OR IGNORE` 的静默丢写


def _plant_residue(target: Db, account_id: str, seat: str) -> None:
    """在目标库里放一个「验收残渣」：一个测试号占着某个号上的某个位子。

    这就是 2026-10-15 真库上发生的事——`uniq_seat_held` 把迁移那一行挡掉，
    而 `INSERT OR IGNORE` 不报错。
    """
    def plant(c):
        # 免费票挂在最便宜的那一项商品上（`offer_id` 有外键），和迁移自己一样。
        offer = migrate_v2._free_offer(c)
        c.execute("INSERT INTO users(user_id, email, password_hash, status,"
                  " verified_at, created_at) VALUES ('u_res','boss@chatshare.invalid',"
                  " '!x','active',1,1)")
        c.execute("INSERT INTO orders(order_id, user_id, offer_id, kind, tier, seats,"
                  " days, amount_minor, status, provider, created_at, paid_at)"
                  " VALUES ('o_res','u_res',?,'purchase','free',14,?,0,'paid','free',1,1)",
                  (offer, 3650))
        c.execute("INSERT INTO entitlements(entitlement_id, user_id, tier, seats,"
                  " source_order_id, starts_at, ends_at, retained_until, state,"
                  " created_at) VALUES ('e_res','u_res','free',14,'o_res',1,0,0,'active',1)")
        c.execute("INSERT INTO seat_bindings(entitlement_id, seat, state, reason,"
                  " assigned_at, account_id, vehicle) VALUES"
                  " ('e_res',?,'active','assign',1,?,14)", (seat, account_id))

    target.write_now(plant)


def test_位子被占着时_丢写要报出来(tmp_path):
    """位子上坐着别人时，**不能一声不响地过去**。

    这是一个真的漏在真库上发生过的错：V2 的免费用户在 V3 里没有席位，而
    `apply_to` 的计数把他也算成「坐上去了」——因为计数数的是「计划里有几个人」，
    不是「库里真的坐上去几个人」。等到发现，是核对列表的最后一行。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_a", "a@example.com")
    _mount(conn, "u_a", "acc-free", NOW - 30 * DAY)
    conn.commit()
    conn.close()

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    _plant_residue(target, "acc-free", "seat-1")

    found = migrate_v2.plan(source)
    counts = migrate_v2.apply_to(target, found, log=lambda *_: None)

    assert counts["free"] == 0, "他没坐上去，不能算坐上去"
    assert counts["free_blocked"] == 1
    assert "u_a" in counts["free_blocked_detail"][0]
    assert "e_res" in counts["free_blocked_detail"][0], "要说清位子上是谁"
    # 核对那一层仍然要报（两处各自独立地看得见这件事）
    assert any("没有免费席位" in line
               for line in migrate_v2.verify_free(target, found, seats_per_car=14))
    target.close()


def test_重跑时本来就坐着的人不算丢写(tmp_path):
    """`rowcount == 0` 有两种意思，判据是**位子上是谁**，不是写没写进去。

    重跑时这一行本来就在（那是幂等），把它算成丢写会让每一次重跑都报一个
    假的「有人没坐上去」——而假警报会让人开始忽略真警报。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_a", "a@example.com")
    _mount(conn, "u_a", "acc-free", NOW - 30 * DAY)
    conn.commit()
    conn.close()

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    found = migrate_v2.plan(source)
    migrate_v2.apply_to(target, found, log=lambda *_: None)
    again = migrate_v2.apply_to(target, found, log=lambda *_: None)

    assert again["free"] == 1 and again["free_blocked"] == 0
    target.close()


def test_有丢写时命令返回非零(tmp_path, capsys):
    """**退出码是给脚本看的。** 丢写只在日志里说一句、退出码照旧是 0 的话，
    切换脚本会一路往下走，而我们以为它过了。"""
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_a", "a@example.com")
    _mount(conn, "u_a", "acc-free", NOW - 30 * DAY)
    conn.commit()
    conn.close()

    target_path = tmp_path / "v3.db"
    target = Db(target_path)
    target.migrate()
    target.write_now(offers.sync_on)
    _plant_residue(target, "acc-free", "seat-1")
    target.close()

    code = migrate_v2.main(["--source", str(source), "--target", str(target_path),
                            "--apply"])
    out = capsys.readouterr().out
    assert code == 1
    assert "被别人占着" in out
    assert "purge_residue" in out, "要告诉人下一步做什么"


def test_注销等待期的人挂一条待办_重跑不重复挂(tmp_path):
    """V2 有一个 V3 没有的状态：`pending_deletion`。

    「什么时候真的删掉他」是对那个人有承诺的事，而 V2 的库里**没有一列**记着
    那个日期。所以不猜——挂一条待办去让人填。光打一行日志不算交代：日志七天
    就滚掉了。

    同时它必须**只挂一条**：迁移的头等性质是能重跑，而重复的待办在这里不携带
    任何信息（回调重投那一种才携带）。
    """
    source = tmp_path / "v2.db"
    conn = _v2(source)
    _user(conn, "u_1", "a@example.com", status="pending_deletion")
    conn.commit()
    conn.close()

    target = Db(tmp_path / "v3.db")
    target.migrate()
    target.write_now(offers.sync_on)
    found = migrate_v2.plan(source)
    first = migrate_v2.apply_to(target, found, log=lambda *_: None)
    assert first["pending_deletion"] == 1
    migrate_v2.apply_to(target, found, log=lambda *_: None)

    rows = target.read_now(lambda c: [dict(r) for r in c.execute(
        "SELECT kind, ref, detail, state FROM ops_queue")])
    assert len(rows) == 1, f"重跑挂重复了：{rows}"
    assert rows[0]["kind"] == "v2_pending_deletion"
    assert rows[0]["ref"] == "u_1"
    target.close()


def test_待办种类在后台有中文名(tmp_path):
    """后台那一列要是英文常量，看的人得先去翻代码——FH4 立的就是这条。"""
    from carpool import admin
    assert admin.queue_kind_label("v2_pending_deletion") != "v2_pending_deletion"
