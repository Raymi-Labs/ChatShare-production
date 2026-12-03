"""出口的导入：一个号能不能进聊天，取决于它从哪个 IP 出网。

这份测试守的是**「搬号」的完整性**：凭据、出口、用户代理是一套东西，
少搬一样，上游看到的就是陌生来源，回一个未登录的包，而症状出现在用户
点进聊天的那一刻（不是导入的时候）。
"""
from __future__ import annotations

from carpool.db import Db
from carpool.offers import sync_on

from carpool import accounts, clock, import_egress


def _db(tmp_path) -> Db:
    db = Db(tmp_path / "t.db")
    db.migrate()
    db.write_now(sync_on)
    return db


def test_出口和绑定一起进来(tmp_path):
    db = _db(tmp_path)
    db.write_now(lambda c: accounts.add_on(c, "acc-1", "plus"))
    db.write_now(lambda c: accounts.put_credentials_on(
        c, "acc-1", session_token="sess-x", access_token="a", jar={},
        user_agent="ua", originator="", at=clock.now()))
    from tests.conftest import profile_account
    profile_account(db, "acc-1")
    payload = {
        "egress": [{"egress_id": "g_a", "url": "socks5h://u:p@1.2.3.4:1080",
                    "label": "IP-1", "max_accounts": 3, "state": "healthy"}],
        "bindings": {"acc-1": "g_a"},
    }
    import_egress.apply_to(db, payload, log=lambda *_: None)

    url, state = db.read_now(lambda c: tuple(c.execute(
        "SELECT url, state FROM egress WHERE egress_id='g_a'").fetchone()))
    assert url.startswith("socks5h://") and state == "active", "healthy 要映射成 active"
    assert db.read_now(lambda c: c.execute(
        "SELECT egress_id FROM accounts WHERE account_id='acc-1'").fetchone()[0]) == "g_a"
    # **凭据接口要把它带出去**：镜像靠这个字段决定从哪个出口出网。
    found = db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))
    assert found is not None and found["proxy"].startswith("socks5h://")
    db.close()


def test_下线状态的出口照样搬绑定_只是先不用(tmp_path):
    """`down` 的出口也把绑定关系搬过来：出口恢复了是改一个字段的事，
    而缺了绑定关系就得从头查一遍哪个号走哪个出口。"""
    db = _db(tmp_path)
    db.write_now(lambda c: accounts.add_on(c, "acc-1", "plus"))
    import_egress.apply_to(db, {
        "egress": [{"egress_id": "g_b", "url": "socks5h://x:y@5.6.7.8:1080",
                    "label": "", "max_accounts": 3, "state": "down"}],
        "bindings": {"acc-1": "g_b"},
    }, log=lambda *_: None)
    assert db.read_now(lambda c: c.execute(
        "SELECT state FROM egress WHERE egress_id='g_b'").fetchone()[0]) == "paused"
    assert db.read_now(lambda c: c.execute(
        "SELECT egress_id FROM accounts WHERE account_id='acc-1'").fetchone()[0]) == "g_b"
    db.close()


def test_库里没有的号跳过并报数(tmp_path):
    """V2 有 39 个号，搬过来的是一部分。给不存在的号写绑定会撞外键，
    而一个外键报错会让整次导入回滚——连已经对的那些也一起没了。"""
    db = _db(tmp_path)
    db.write_now(lambda c: accounts.add_on(c, "acc-1", "plus"))
    counts = import_egress.apply_to(db, {
        "egress": [{"egress_id": "g_c", "url": "socks5h://a:b@9.9.9.9:1080",
                    "label": "", "max_accounts": 3, "state": "healthy"}],
        "bindings": {"acc-1": "g_c", "acc-not-here": "g_c"},
    }, log=lambda *_: None)
    assert counts["bound"] == 1 and counts["missing"] == 1
    db.close()


def test_重复导入是幂等的(tmp_path):
    db = _db(tmp_path)
    db.write_now(lambda c: accounts.add_on(c, "acc-1", "plus"))
    payload = {"egress": [{"egress_id": "g_d", "url": "socks5h://k:l@1.1.1.1:1080",
                           "label": "", "max_accounts": 3, "state": "healthy"}],
               "bindings": {"acc-1": "g_d"}}
    import_egress.apply_to(db, payload, log=lambda *_: None)
    counts = import_egress.apply_to(db, payload, log=lambda *_: None)
    assert counts["egress_new"] == 0
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM egress").fetchone()[0]) == 1
    db.close()
