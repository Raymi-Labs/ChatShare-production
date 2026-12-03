"""切换前清残渣：判据、真钱护栏、以及删干净。

这一份测的是**删除**。删除的错法只有两种，而两种都很贵：删多了（动了真人）
和删少了（残渣还在，于是迁移又静默丢写一次）。所以这里两头都要钉住：

  * 白名单里的人一行都不能少（哪怕他占着一个免费席位）；
  * 付过真钱的人一个都不能动，**并且要被报出来**——静默跳过等于没护栏；
  * 删完 `PRAGMA foreign_key_check` 必须干净：挂在空外键上的行会在
    下一次写入时炸，而那可能是切换之后。
"""
from __future__ import annotations

import sqlite3

from carpool import purge_residue
from tests.conftest import add_account, make_user


def _v2_copy(path, ids) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE users (user_id TEXT PRIMARY KEY, email TEXT)")
    conn.executemany("INSERT INTO users(user_id, email) VALUES (?,?)",
                     [(uid, f"{uid}@real.com") for uid in ids])
    conn.commit()
    conn.close()


def _free_seat(db, user_id: str) -> str:
    """给一个人一张免费票（走真的领取路径，不手写行）。返回 entitlement_id。"""
    from carpool import clock, free
    ent = db.write_now(lambda c: free.claim_on(c, user_id, clock.now()))
    return ent.entitlement_id


def test_不在V2里的都算残渣(tmp_path):
    _v2_copy(tmp_path / "v2.db", ["u_real1", "u_real2"])
    from carpool.db import Db
    db = Db(tmp_path / "t.db")
    db.migrate()
    test_user = make_user(db, "test@chatshare.invalid")
    # 白名单是**按 id** 认的，不是按邮箱：V2 的用户搬过来之后 id 不变。
    # 所以这个「真人」直接写成 V2 里的那个 id。
    db.write_now(lambda c: c.execute(
        "INSERT INTO users(user_id, email, password_hash, status, verified_at,"
        " created_at) VALUES ('u_real1','real1@real.com','!x','active',1,1)"))
    residue = db.read_now(lambda c: purge_residue.find_residue(
        c, purge_residue.kept_ids(tmp_path / "v2.db")))
    assert [r["user_id"] for r in residue] == [test_user], "白名单里的人不该在名单里"
    db.close()


def test_付过真钱的人不删并且被报出来(tmp_path, capsys):
    """护栏的两种错法都要挡住：把付过钱的人删了，和**不声不响地跳过**他。"""
    _v2_copy(tmp_path / "v2.db", [])
    from carpool.db import Db
    db = Db(tmp_path / "t.db")
    db.migrate()
    from carpool import offers
    db.write_now(offers.sync_on)
    add_account(db, "acc-1")
    payer = make_user(db, "payer@example.com")
    plain = make_user(db, "plain@example.com")
    # 一笔真钱订单：`provider` 是渠道自己的名字，不在测试名单里。
    db.write_now(lambda c: c.execute(
        "INSERT INTO orders(order_id, user_id, offer_id, kind, entitlement_id, tier,"
        " seats, days, amount_minor, status, provider, provider_txn, created_at,"
        " paid_at) VALUES ('o_pay',?,?,'purchase',NULL,'plus',3,30,1200,'paid',"
        "'epay','tx-1',1760000000,1760000000)",
        (payer, offers.offer_id_of("plus", 3, 30))))
    db.close()

    code = purge_residue.main(["--source", str(tmp_path / "v2.db"),
                               "--db", str(tmp_path / "t.db"), "--apply"])
    out = capsys.readouterr().out
    assert code == 0
    assert "payer@example.com" in out and "一个都不动" in out

    db = Db(tmp_path / "t.db")
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM users WHERE user_id=?", (payer,)).fetchone()[0]) == 1, \
        "付过钱的人被删了"
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM users WHERE user_id=?", (plain,)).fetchone()[0]) == 0
    db.close()


def test_删干净_外键不挂空(tmp_path):
    """一个残渣用户在库里到处都是行：票、席位、订单、会话、登录会话。
    少删一处，剩下的那行事后就挂在一个不存在的 user_id 上。

    白名单里同时放一个**真人**（他也有票、有席位）：这一条要证明的是
    「删得干净」不等于「删得多」。
    """
    from carpool.db import Db
    db = Db(tmp_path / "t.db")
    db.migrate()
    from carpool import offers
    db.write_now(offers.sync_on)
    keep = make_user(db, "keep@example.com")
    _v2_copy(tmp_path / "v2.db", [keep])
    add_account(db, "acc-free", tier="free", purpose="free")
    _free_seat(db, keep)   # 真人在同一辆车上也有一个位子
    gone = make_user(db, "gone@example.com")
    _free_seat(db, gone)   # 残渣占着一个**真的**免费号上的位子
    def rows(c):
        c.execute("INSERT INTO conversations(conv_id, user_id, account_id, seat,"
                  " title, mode, created_at, last_seen_at)"
                  " VALUES ('c1',?,'acc-free','seat-1','hi','writable',1,1)", (gone,))
        c.execute("INSERT INTO sessions(sid, user_id, user_agent, ip_digest,"
                  " created_at, last_seen, expires_at)"
                  " VALUES ('s1',?,'x','y',1,1,9999999999)", (gone,))
        c.execute("INSERT INTO announcements(announcement_id, title, body, state,"
                  " created_at) VALUES ('a1','t','b','published',1)")
        c.execute("INSERT INTO announcement_reads(user_id, announcement_id, read_at)"
                  " VALUES (?,'a1',1)", (gone,))
        # 用量计数**不认人**，只认 (号, 位子)。删掉的人留下的计数会被下一个
        # 坐上这个位子的人继承——那不是他的额度。位子号是分配出来的，
        # 所以这里按**实际**坐的位子写，不猜号。
        for uid, used in ((keep, 7), (gone, 3)):
            seat = c.execute("""SELECT b.seat FROM seat_bindings b
                                JOIN entitlements e ON e.entitlement_id=b.entitlement_id
                                WHERE e.user_id=?""", (uid,)).fetchone()["seat"]
            c.execute("INSERT INTO usage_counters(account_id, seat, feature,"
                      " window_key, used, updated_at)"
                      " VALUES ('acc-free',?,'deep_research','w1',?,1)", (seat, used))

    db.write_now(rows)

    code = purge_residue.main(["--source", str(tmp_path / "v2.db"),
                               "--db", str(tmp_path / "t.db"), "--apply"])
    assert code == 0
    left = db.read_now(lambda c: {
        table: c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("users", "entitlements", "seat_bindings", "orders",
                      "conversations", "sessions", "announcement_reads")})
    assert left == {"users": 1, "entitlements": 1, "seat_bindings": 1, "orders": 1,
                    "conversations": 0, "sessions": 0, "announcement_reads": 0}, \
        "真人那一份（票、席位、订单）不该少"
    usage = db.read_now(lambda c: [tuple(r) for r in c.execute(
        "SELECT seat, used FROM usage_counters ORDER BY seat")])
    keep_seat = db.read_now(lambda c: c.execute(
        """SELECT b.seat FROM seat_bindings b
           JOIN entitlements e ON e.entitlement_id=b.entitlement_id
           WHERE e.user_id=?""", (keep,)).fetchone()["seat"])
    assert usage == [(keep_seat, 7)], "真人那个位子的计数要留着，别人的要清掉"
    assert db.read_now(lambda c: c.execute(
        "PRAGMA foreign_key_check").fetchall()) == []
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM users WHERE user_id=?", (keep,)).fetchone()[0]) == 1
    db.close()


def test_只看不删(tmp_path):
    """默认那一次必须**一个字节都不改**——它是我在切换前拿来核对名单的。"""
    _v2_copy(tmp_path / "v2.db", [])
    from carpool.db import Db
    db = Db(tmp_path / "t.db")
    db.migrate()
    make_user(db, "test@chatshare.invalid")
    before = db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM users").fetchone()[0])
    code = purge_residue.main(["--source", str(tmp_path / "v2.db"),
                               "--db", str(tmp_path / "t.db")])
    assert code == 0
    # **比内容，不比字节。** 库是 WAL 模式，写进 `-wal` 的那些改动在检查点之前
    # 不会落到 `.db` 文件里——按字节比会得到「什么都没改」，而那正是这条测试
    # 最不该有的假绿。
    after = db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM users").fetchone()[0])
    assert after == before == 1
    db.close()


def test_白名单里的人占着免费席位也不动(tmp_path):
    """白名单是**唯一的**判据。免费席位上的真人也算真人——那正是迁移刚刚给
    V2 的免费用户安排好的位子。"""
    _v2_copy(tmp_path / "v2.db", ["u_real1"])
    from carpool.db import Db
    db = Db(tmp_path / "t.db")
    db.migrate()
    from carpool import offers
    db.write_now(offers.sync_on)
    add_account(db, "acc-free", tier="free", purpose="free")
    db.write_now(lambda c: c.execute(
        "INSERT INTO users(user_id, email, password_hash, status, verified_at,"
        " created_at) VALUES ('u_real1','real1@real.com','!x','active',1,1)"))
    _free_seat(db, "u_real1")
    purge_residue.main(["--source", str(tmp_path / "v2.db"),
                        "--db", str(tmp_path / "t.db"), "--apply"])
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM seat_bindings").fetchone()[0]) == 1
    db.close()


def test_认不出的地址默认留着(tmp_path, capsys):
    """**判据要往「留」那一侧倒。**

    真库上碰到过一个没有订单、没有票、但一看就是真人注册的地址
    （`cstl850c0u@maxxspace.com`）。留着它只占一行；删了就是把一个真人的
    账号弄没了。所以「不在 V2 里」只是**候选**，还得是测试域名才真的删。
    """
    _v2_copy(tmp_path / "v2.db", [])
    from carpool.db import Db
    db = Db(tmp_path / "t.db")
    db.migrate()
    stranger = make_user(db, "someone@theircompany.com")
    trash = make_user(db, "walk-1@chatshare.invalid")

    code = purge_residue.main(["--source", str(tmp_path / "v2.db"),
                               "--db", str(tmp_path / "t.db"), "--apply"])
    out = capsys.readouterr().out
    assert code == 0
    assert "someone@theircompany.com" in out and "不认识" in out
    left = db.read_now(lambda c: {r["email"] for r in c.execute("SELECT email FROM users")})
    assert left == {"someone@theircompany.com"}, "不认识的地址被删了"
    assert trash not in left
    db.close()
