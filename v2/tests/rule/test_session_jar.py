"""整包 cookie 的快照：让上游给的放行票据活过重启。

jar 是进程内的（`client._sessions`），而我们每次部署都会重启。不落库的话，
上游刚给我们的 `cf_clearance` 会随重启蒸发，下一个用户撞上的就是挑战页。
"""
import asyncio
import json

from chatshare import clock
from chatshare.pool import accounts, session_jar
from chatshare.upstream import client
from chatshare.upstream.credentials import JAR_KIND

NOW = 1_790_000_000


def run(coro):
    return asyncio.run(coro)


def _jar(monkeypatch, mapping):
    monkeypatch.setattr(client, "known_accounts", lambda: sorted(mapping))
    monkeypatch.setattr(client, "jar_of", lambda account_id: dict(mapping.get(account_id, {})))


def _stored(db, account_id):
    return run(session_jar._stored(db, account_id))


def test_变了才写(db, seed, monkeypatch):
    """凭据是「轮换即新增一行」的写法，每轮都写会在表里一天堆几百行垃圾。"""
    account = seed("a_jar00000000000001")
    _jar(monkeypatch, {account: {"cf_clearance": "v1"}})

    assert run(session_jar.snapshot(db, at=NOW)) == 1
    assert json.loads(_stored(db, account)) == {"cf_clearance": "v1"}

    # 没变 → 不再写
    assert run(session_jar.snapshot(db, at=NOW + 300)) == 0
    with db.read() as conn:
        rows = conn.execute("SELECT COUNT(*) FROM account_credentials WHERE account_id=?"
                            " AND kind=?", (account, JAR_KIND)).fetchone()[0]
    assert rows == 1

    # 变了 → 写新的一版，旧版退休
    _jar(monkeypatch, {account: {"cf_clearance": "v2"}})
    assert run(session_jar.snapshot(db, at=NOW + 600)) == 1
    assert json.loads(_stored(db, account)) == {"cf_clearance": "v2"}


def test_会话令牌不搬进jar(db, seed, monkeypatch):
    """它是 `sess` 那份凭据的事；搬进来只会多一份可能过期的副本。"""
    account = seed("a_jar00000000000002")
    _jar(monkeypatch, {account: {
        "__Secure-next-auth.session-token": "S",
        "__Secure-next-auth.session-token.0": "chunk",
        "cf_clearance": "clear",
    }})

    run(session_jar.snapshot(db, at=NOW))

    assert json.loads(_stored(db, account)) == {"cf_clearance": "clear"}


def test_空jar不写(db, seed, monkeypatch):
    account = seed("a_jar00000000000003")
    _jar(monkeypatch, {account: {}})
    assert run(session_jar.snapshot(db, at=NOW)) == 0
    assert _stored(db, account) is None


def test_快照出来的jar下次出网会带上(db, seed, monkeypatch):
    """整条链路的闭环：快照 → 落库 → 下一枪按租约带上。"""
    from chatshare.upstream.credentials import cookies_of

    account = seed("a_jar00000000000004")
    run(accounts.put_credential(db, account, "sess", "sess-tok"))
    _jar(monkeypatch, {account: {"cf_clearance": "clear"}})
    run(session_jar.snapshot(db, at=NOW))

    stored = run(accounts.credentials_of(db, account))
    cookies = cookies_of(stored)

    assert cookies["cf_clearance"] == "clear"
    assert cookies["__Secure-next-auth.session-token"] == "tok"
