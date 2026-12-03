"""版本化迁移：一个已经有真实数据的库，能不能安全地升级。

在写这份之前，`migrate()` 是「把 schema.sql 整个跑一遍」，靠的全是
`CREATE TABLE IF NOT EXISTS`。第一次生产写入之前那样够了；现在库里已经有
用户、订单和席位，改表就必须是**有序、幂等、可回滚**的，而不是「再跑一遍建表」。

最要紧的一条是最后那组：已经在跑的库升级后，**数据还在、新列有默认值、
旧的标记表消失**。迁移写错了在空库上看不出来——空库怎么跑都是对的。
"""
from __future__ import annotations

import sqlite3

import pytest
from carpool.db import Db, _statements

from carpool import clock
from carpool import db as db_module

MIGRATIONS = db_module._MIGRATIONS


def _baseline_sql() -> str:
    return (MIGRATIONS / "0001_baseline.sql").read_text(encoding="utf-8")


def test_a_fresh_database_gets_every_table(db):
    tables = set(db.read_now(lambda c: [
        row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]))
    for expected in ("users", "orders", "entitlements", "seat_bindings", "offers",
                     "entry_tickets", "accounts", "account_credentials", "egress",
                     "heartbeat",
                     "conversations", "usage_counters", "announcements",
                     "announcement_reads", "compensations", "audit_events",
                     "ops_queue", "deletion_requests", "schema_migrations"):
        assert expected in tables, expected
    # The marker table the ledger replaced is gone.
    assert "schema_version" not in tables


def test_the_ledger_records_each_file_once(db):
    """台账记的必须**正好**是 migrations 目录里那些文件，一份一行、按序号。

    写死成 `[1, 2]` 的版本在这份文件第一次加迁移时就会红，而它红的原因是
    「多了一份迁移」——那是正常操作，不是回归。所以判据从磁盘上取：
    两边对不上才是真的有问题（漏跑一份、或者编号撞了）。
    """
    files = sorted(MIGRATIONS.glob("*.sql"),
                   key=lambda p: int(p.name.split("_", 1)[0]))
    rows = db.read_now(lambda c: [tuple(r) for r in c.execute(
        "SELECT version, name FROM schema_migrations ORDER BY version")])
    assert [r[0] for r in rows] == list(range(1, len(files) + 1))
    assert [r[1] for r in rows] == [path.name for path in files]

    before = db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
    db.migrate()
    after = db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
    assert after == before, "第二次跑又写了一遍台账"


# ---------------------------------------------------------------- 已在跑的库


@pytest.fixture
def legacy_db(tmp_path):
    """A database in the shape the running one is in: baseline tables, real rows,
    and no ledger at all."""
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(_baseline_sql())
    now = clock.now()
    conn.execute("INSERT INTO users(user_id, email, password_hash, status, verified_at, created_at)"
                 " VALUES ('u_1','a@example.com','pbkdf2_sha256$x$y$z','active',?,?)", (now, now))
    conn.execute("INSERT INTO offers(offer_id, tier, seats, days, price_minor, listed)"
                 " VALUES ('plus-3-30d','plus',3,30,3100,1)")
    conn.execute("INSERT INTO orders(order_id, user_id, offer_id, kind, tier, seats, days,"
                 " amount_minor, status, created_at, paid_at, hold_seat)"
                 " VALUES ('o_1','u_1','plus-3-30d','purchase','plus',3,30,3100,'paid',?,?,'')", (now, now))
    conn.execute("INSERT INTO entitlements(entitlement_id, user_id, tier, seats, source_order_id,"
                 " starts_at, ends_at, retained_until, state, created_at)"
                 " VALUES ('e_1','u_1','plus',3,'o_1',?,?,?,'active',?)",
                 (now, now + 30 * clock.DAY, now + 33 * clock.DAY, now))
    conn.execute("INSERT INTO seat_bindings(entitlement_id, seat, state, reason, assigned_at)"
                 " VALUES ('e_1','seat-1','active','assign',?)", (now,))
    conn.close()
    return str(path)


def test_an_existing_database_keeps_its_rows(legacy_db):
    db = Db(legacy_db)
    db.migrate()
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM users").fetchone()[0]) == 1
    row = db.read_now(lambda c: dict(c.execute(
        "SELECT o.order_id, o.status, o.amount_minor, e.ends_at, s.seat"
        " FROM orders o JOIN entitlements e USING(user_id) JOIN seat_bindings s"
        " ON s.entitlement_id = e.entitlement_id").fetchone()))
    assert row["order_id"] == "o_1" and row["status"] == "paid" and row["amount_minor"] == 3100
    assert row["seat"] == "seat-1"


def test_the_new_columns_arrive_with_defaults(legacy_db):
    """An old row has no account and no vehicle. Empty and 0 are the honest
    answers — inventing a value here would put a passenger on a car that does
    not exist."""
    db = Db(legacy_db)
    db.migrate()
    binding = db.read_now(lambda c: dict(c.execute(
        "SELECT account_id, vehicle, seat FROM seat_bindings").fetchone()))
    assert binding["account_id"] == "" and binding["vehicle"] == 0
    assert binding["seat"] == "seat-1"


def test_the_ledger_is_written_for_a_database_that_predates_it(legacy_db):
    """The running databases have the tables and no ledger. The baseline must
    re-run harmlessly (every statement in it is `IF NOT EXISTS`) and only the
    later files must change anything."""
    db = Db(legacy_db)
    db.migrate()
    versions = db.read_now(lambda c: [r[0] for r in c.execute(
        "SELECT version FROM schema_migrations ORDER BY version")])
    assert versions == list(range(1, len(list(MIGRATIONS.glob("*.sql"))) + 1))
    tables = set(db.read_now(lambda c: [
        row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]))
    assert "accounts" in tables and "schema_version" not in tables


# ---------------------------------------------------------------- 失败与顺序


def test_a_failing_migration_changes_nothing_and_is_not_recorded(tmp_path, monkeypatch):
    """Half a migration is worse than none: the ledger would say it ran, and the
    tables it did not create would be missing forever."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_good.sql").write_text("CREATE TABLE t_one (id INTEGER PRIMARY KEY);")
    (migrations / "0002_bad.sql").write_text(
        "CREATE TABLE t_two (id INTEGER PRIMARY KEY);\n"
        "CREATE TABLE t_two (id INTEGER PRIMARY KEY);")   # 同名表，第二条必然失败
    monkeypatch.setattr(db_module, "_MIGRATIONS", migrations)

    db = Db(tmp_path / "t.db")
    with pytest.raises(sqlite3.OperationalError):
        db.migrate()
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]) == 1
    tables = set(db.read_now(lambda c: [
        row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]))
    assert "t_one" in tables
    assert "t_two" not in tables, "失败的那份留了半截"


def test_files_run_in_version_order_not_name_order(tmp_path, monkeypatch):
    """`9_` and `10_`: sorted as strings, ten comes first. The ledger is numeric,
    so the order has to be too."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "9_ninth.sql").write_text("CREATE TABLE t9 (id INTEGER PRIMARY KEY);")
    (migrations / "10_tenth.sql").write_text(
        "CREATE TABLE t10 (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO t9(id) VALUES (1);")      # 只有 9 先跑，这条才有表可插
    monkeypatch.setattr(db_module, "_MIGRATIONS", migrations)

    db = Db(tmp_path / "t.db")
    db.migrate()
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM t9").fetchone()[0]) == 1
    versions = db.read_now(lambda c: [r[0] for r in c.execute(
        "SELECT version FROM schema_migrations ORDER BY version")])
    assert versions == [9, 10]


# ---------------------------------------------------------------- 切语句


def test_statements_ignore_comments_and_empty_pieces():
    text = ("-- 一整行注释；里面还有中文分号\n"
            "CREATE TABLE a (x INTEGER);   -- 行尾注释\n"
            "\n"
            "-- 又一段注释\n"
            "CREATE INDEX i ON a(x);\n")
    got = _statements(text)
    assert got == ["CREATE TABLE a (x INTEGER)", "CREATE INDEX i ON a(x)"]


def test_semicolons_inside_comments_do_not_split_a_statement():
    """The comments in these files are Chinese prose and use the full-width `；`,
    but a half-width one would silently cut a statement in half — and the half
    that survives is not obviously wrong until it runs."""
    text = "-- 这一行；有半角分号; 也有全角\nCREATE TABLE a (x INTEGER);\n"
    assert _statements(text) == ["CREATE TABLE a (x INTEGER)"]


def test_an_applied_migration_may_not_be_edited_afterwards(tmp_path, monkeypatch):
    """Editing a file that already ran gives two machines the same version
    number and different tables — and after that, nothing about the schema can
    be inferred from the ledger. The ledger keeps a checksum to refuse it."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    first = migrations / "0001_one.sql"
    first.write_text("CREATE TABLE t_one (id INTEGER PRIMARY KEY);")

    monkeypatch.setattr(db_module, "_MIGRATIONS", migrations)
    path = tmp_path / "t.db"
    Db(path).migrate()

    first.write_text("CREATE TABLE t_one (id INTEGER PRIMARY KEY, extra TEXT);")
    with pytest.raises(RuntimeError, match="被改动过"):
        Db(path).migrate()


def test_a_migration_written_after_the_fact_is_fine(tmp_path, monkeypatch):
    """Only an *applied* file is frozen. Adding a new one is the whole point."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_one.sql").write_text("CREATE TABLE t_one (id INTEGER PRIMARY KEY);")
    monkeypatch.setattr(db_module, "_MIGRATIONS", migrations)
    path = tmp_path / "t.db"
    Db(path).migrate()

    (migrations / "0002_two.sql").write_text("ALTER TABLE t_one ADD COLUMN extra TEXT;")
    db = Db(path)
    db.migrate()
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]) == 2


def test_嵌套的写事务会报错而不是卡住(tmp_path):
    """写锁是**可重入**的，这是有意的。

    不重入的话，「在写事务里又开一个写事务」这个错误的表现是**永久卡住**：
    没有报错、没有堆栈，只有一个不再响应的进程——实测踩过一次，
    在 `write_now` 的 lambda 里又调了一次 `write_now`，整个套件停在那里。

    可重入之后，同一个线程第二次进来会在 `BEGIN IMMEDIATE` 处拿到
    `cannot start a transaction within a transaction`——一条直接指出
    「哪两层撞上了」的报错。
    """
    import sqlite3

    import pytest
    from carpool.db import Db

    db = Db(tmp_path / "nested.db")
    db.migrate()

    def nested(conn):
        return db.write_now(lambda inner: inner.execute("SELECT 1"))

    with pytest.raises(sqlite3.OperationalError):
        db.write_now(nested)
    db.close()


def test_0017_upgrade_preserves_existing_credentials(tmp_path, monkeypatch):
    paths = sorted(MIGRATIONS.glob("*.sql"))
    class Through17:
        def glob(self, pattern): return [p for p in paths if int(p.name[:4]) <= 17]
    database = Db(tmp_path / "upgrade.db")
    with monkeypatch.context() as patch:
        patch.setattr(db_module, "_MIGRATIONS", Through17())
        database.migrate()
    from carpool import accounts
    database.write_now(lambda c: accounts.add_on(c, "a", at=1))
    database.write_now(lambda c: c.execute("INSERT INTO account_credentials(account_id,version,created_at) VALUES ('a',1,1)"))
    database.migrate()
    database.migrate()
    assert database.read_now(lambda c: c.execute("SELECT cookie_expires FROM account_credentials").fetchone()[0]) == "{}"
    database.close()


def test_0017_cross_vm_profile_names_remain_valid(tmp_path, monkeypatch):
    from carpool import accounts
    paths = sorted(MIGRATIONS.glob("*.sql"))
    class Through17:
        def glob(self, pattern): return [p for p in paths if int(p.name[:4]) <= 17]
    database = Db(tmp_path / "profiles.db")
    with monkeypatch.context() as patch:
        patch.setattr(db_module, "_MIGRATIONS", Through17())
        database.migrate()
    for aid, slot, profile in (("a","vm-a","main"),("b","vm-b","main"),("c","vm-c","")):
        database.write_now(lambda c: accounts.add_on(c, aid, at=1))
        database.write_now(lambda c: c.execute("UPDATE accounts SET slot_id=?,slot_webchat_id=? WHERE account_id=?", (slot,profile,aid)))
    database.migrate()
    database.migrate()
    assert database.read_now(lambda c:c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]) == 3
    with pytest.raises(sqlite3.IntegrityError):
        database.write_now(lambda c:c.execute("UPDATE accounts SET slot_id='vm-a',slot_webchat_id='main' WHERE account_id='c'"))
    database.close()
