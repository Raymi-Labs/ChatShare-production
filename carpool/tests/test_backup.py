"""备份与恢复演练。

**从没恢复过的备份不算备份**，所以这一份测的重点在 `drill`：它必须在
备份坏了、少了表、或者里面是空的时候说出来，而不是安静地打印「已备份」。
"""
from __future__ import annotations

import sqlite3

from carpool.db import Db
from carpool.offers import sync_on

from carpool import backup, clock


def _db(path) -> Db:
    """一个「线上库」：结构齐、**有真数据**。

    至少要有一个人：对账的判据之一是「备份里某张表是空的而线上有数据」，
    而一个本来就空的库会让那条判据永远不成立——于是测试通过得毫无意义。
    """
    from carpool import users
    db = Db(path)
    db.migrate()
    db.write_now(sync_on)
    db.write_now(lambda c: users.create_on(c, "someone@example.com", "pw1234", 1))
    db.close()
    return db


def test_备份出来的库能打开(tmp_path):
    source = tmp_path / "live.db"
    _db(source)

    made = backup.backup_to(source, tmp_path / "backups")

    assert made.exists()
    # 打开的判据是**能查到表**，不是「文件存在」。
    counts = backup._counts(made)
    assert counts["offers"] == 18


def test_备份的是自洽的一份_不是碎片(tmp_path):
    """WAL 下 `cp` 拿到的可能缺最新事务，或者需要另一个文件才打得开。

    用一个刚写完还没 checkpoint 的连接来验：写完立刻备份，备份里要有那一条。
    """
    source = tmp_path / "live.db"
    db = Db(source)
    db.migrate()
    db.write_now(sync_on)
    # 立刻写一条，然后**不关连接**就备份。
    db.write_now(lambda c: c.execute(
        "INSERT INTO announcements(announcement_id, title, body, state, created_at)"
        " VALUES ('a_1','标题','正文','draft',?)", (clock.now(),)))

    made = backup.backup_to(source, tmp_path / "backups")
    db.close()

    assert backup._counts(made)["announcements"] == 1


def test_只留最近若干份(tmp_path):
    source = tmp_path / "live.db"
    _db(source)
    directory = tmp_path / "backups"
    # 造 5 份，keep=2。名字里就是时间戳，所以「最近的」= 文件名最大的那几个。
    for i in range(5):
        target = directory / f"carpool-2026010{i}-000000.db"
        directory.mkdir(exist_ok=True)
        target.write_bytes(b"")
    removed = backup._prune(directory, 2)
    assert len(removed) == 3
    assert len(list(directory.glob("carpool-*.db"))) == 2


def test_演练对得上的时候通过(tmp_path, monkeypatch):
    # 日期和时间可以包含 18；不能把文件名里的数字误认成 offers 的行数。
    monkeypatch.setattr(backup, "_stamp", lambda: "20261018-181818")
    source = tmp_path / "live.db"
    _db(source)
    backup.backup_to(source, tmp_path / "backups")
    ok, note = backup.drill(source, tmp_path / "backups")
    assert ok, note
    assert note.endswith("张表，用户 1，订单 0，权益 0")
    assert "offers" not in note


def test_没有备份时演练失败(tmp_path):
    source = tmp_path / "live.db"
    _db(source)
    ok, note = backup.drill(source, tmp_path / "nothing")
    assert not ok and "没有备份" in note


def test_备份打不开时演练失败(tmp_path):
    """比「文件存在」更糟的是「文件在但是坏的」——那会让人以为有备份。"""
    source = tmp_path / "live.db"
    _db(source)
    directory = tmp_path / "backups"
    directory.mkdir()
    (directory / "carpool-20260101-000000.db").write_bytes(b"not a database")
    ok, note = backup.drill(source, directory)
    assert not ok and "打不开" in note


def test_备份里少了表时演练失败(tmp_path):
    source = tmp_path / "live.db"
    _db(source)
    directory = tmp_path / "backups"
    directory.mkdir()
    thin = directory / "carpool-20260101-000000.db"
    conn = sqlite3.connect(thin)
    conn.execute("CREATE TABLE users(user_id TEXT)")
    conn.execute("INSERT INTO users VALUES ('u_1')")
    conn.commit()
    conn.close()

    ok, note = backup.drill(source, directory)
    assert not ok
    assert "快照清单" in note


def test_备份里表是空的时演练失败(tmp_path):
    """结构对但没有数据，是最容易蒙混过去的一种坏备份。"""
    source = tmp_path / "live.db"
    _db(source)
    directory = tmp_path / "backups"
    directory.mkdir()
    empty = directory / "carpool-20260101-000000.db"
    conn = sqlite3.connect(empty)
    conn.execute("CREATE TABLE users(user_id TEXT)")
    conn.execute("CREATE TABLE orders(order_id TEXT)")
    conn.commit()
    conn.close()

    ok, note = backup.drill(source, directory)
    assert not ok
    assert "快照清单" in note


def test_备份比线上还多时演练失败(tmp_path):
    """备份是**过去某一刻**，所以它只可能比线上少。

    某张表比线上还多，说明这个文件不是这份库的备份——抄错了目录、或者把
    另一个环境的文件放进来了。而「有一份备份」和「有一份**这份库的**备份」
    是两件事：演练要答的是后一件。
    """
    source = tmp_path / "live.db"
    _db(source)
    directory = tmp_path / "backups"
    directory.mkdir()
    # 用线上那份复制一份，再往里多塞一个用户。
    made = backup.backup_to(source, directory)
    conn = sqlite3.connect(made)
    conn.execute("INSERT INTO users(user_id, email, password_hash, status,"
                 " verified_at, created_at, deleted_at, is_admin)"
                 " VALUES ('u_x','extra@example.com','pbkdf2_sha256$1$a$b','active',1,1,0,0)")
    conn.commit()
    conn.close()

    ok, note = backup.drill(source, directory)
    assert not ok, "比线上多的备份被当成好的了"
    assert "快照校验失败" in note


def test_备份是能单独拿走的一个文件(tmp_path):
    """备份文件自己就是完整的：**旁边不该有 `-wal` / `-shm`**。

    源库是 WAL 模式，备份 API 会把页头一起搬过去，于是目标文件也标着 WAL。
    那样任何一次「打开它看看」（演练就会）都会在旁边生成两个文件，而
    「复制那一个 .db」这种最朴素的恢复方式拿到的就是一个缺了最新事务的库。
    真机上实测过：`/opt/carpool-backups` 里一直躺着 `-wal` 和 `-shm`。
    """
    source = tmp_path / "live.db"
    _db(source)
    where = tmp_path / "backups"

    made = backup.backup_to(source, where)
    assert sorted(p.name for p in where.iterdir()) == sorted([made.name, made.with_suffix(".manifest.json").name]), \
        "备份由独立数据库和校验清单组成，不依赖 WAL/SHM"

    with sqlite3.connect(made) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

    # 演练也要打开它——打开之后仍然不该多出文件来。
    ok, note = backup.drill(source, where)
    assert ok, note
    assert sorted(p.name for p in where.iterdir()) == sorted([made.name, made.with_suffix(".manifest.json").name])


def test_清理旧备份时顺手清掉残留的_wal(tmp_path):
    """老备份旁边的 `-wal` / `-shm` 是历史留下的（那时候备份是 WAL 模式）。
    留着比清掉危险：一个 0 字节的 `-wal` 会让「这个文件是不是缺东西」
    这种疑问多出一个来源。"""
    source = tmp_path / "live.db"
    _db(source)
    where = tmp_path / "backups"
    where.mkdir()
    for stamp in ("20260101-000000", "20260102-000000", "20260103-000000"):
        (where / f"carpool-{stamp}.db").write_bytes(b"x")
    (where / "carpool-20260101-000000.db-wal").write_bytes(b"")
    (where / "carpool-20260102-000000.db-shm").write_bytes(b"")

    removed = backup._prune(where, keep=1)

    assert [p.name for p in removed] == ["carpool-20260101-000000.db",
                                        "carpool-20260102-000000.db"]
    assert not list(where.glob("*-wal")) and not list(where.glob("*-shm"))


def test_备份缺少部分记录即使非空也失败(tmp_path):
    source=tmp_path/'live.db';_db(source)
    made=backup.backup_to(source,tmp_path/'backups')
    with sqlite3.connect(made) as c:c.execute('DELETE FROM offers WHERE rowid IN (SELECT rowid FROM offers LIMIT 5)')
    assert backup._counts(made)['offers']>0
    assert not backup.drill(source,tmp_path/'backups')[0]


def test_现库新增记录不影响已封存快照(tmp_path):
    source=tmp_path/'live.db';_db(source)
    backup.backup_to(source,tmp_path/'backups')
    with sqlite3.connect(source) as c:c.execute("UPDATE users SET status='banned'")
    assert backup.drill(source,tmp_path/'backups')[0]


def test_快照清单一致但外键破坏仍失败(tmp_path):
    import json
    source=tmp_path/'live.db';_db(source)
    made=backup.backup_to(source,tmp_path/'backups')
    with sqlite3.connect(made) as c:
        c.execute("CREATE TABLE bad (user_id TEXT REFERENCES users(user_id))")
        c.execute("INSERT INTO bad VALUES ('missing')")
    made.with_suffix('.manifest.json').write_text(json.dumps(dict(file=made.name,sha256=backup._digest(made),counts=backup._counts(made))))
    assert not backup.drill(source,tmp_path/'backups')[0]
