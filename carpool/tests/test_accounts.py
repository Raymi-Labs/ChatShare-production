"""池子的读侧：镜像要的那一份凭据包。

这一份包是**跨进程的接口**：镜像按它构造自己的出网凭证，字段名就是那边
`config.Settings` 的名字。所以这里钉的是两件事——

  1. 包里的字段镜像真的能用（计划、席位份数、出口、cookie 罐）；
  2. **没有凭据的号返回 None**，而不是一个空包。

第 2 条不是洁癖：一个「存在但进不去」的号，镜像会拿它去上游试，
每一次请求都失败一次，而失败的形态是「这个乘客的聊天打不开」——
一个本该在池子门口就答完的问题，跑到了用户面前才暴露。
"""
from __future__ import annotations

import pytest

from carpool import accounts, clock
from tests.conftest import add_account as _add_account


def add_account(*args, **kwargs):
    return _add_account(*args, credentials=False, **kwargs)
from tests.test_allocate import seat_them


def _credential(db, account_id="acc-1", session_token="sess-1", **kw):
    return db.write_now(lambda c: accounts.put_credentials_on(
        c, account_id, session_token=session_token, **kw))


def test_一个号没有凭据时不算存在(db):
    """池子里有这一行，但没采过凭据——对镜像来说它不存在。"""
    add_account(db, "acc-1")
    assert db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1")) is None


def test_根本没这个号也是没有(db):
    assert db.read_now(lambda c: accounts.credentials_for_on(c, "nope")) is None


def test_凭据包的字段是镜像要用的那些(db):
    add_account(db, "acc-1", tier="plus")
    _credential(db, jar={"__cf_bm": "x"}, session_token="sess-a|||b",
                user_agent="UA/1", originator="chatgpt.com", access_token="tok")
    pack = db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))

    # 名字必须是镜像 `config.load_settings` 认的那些：它直接拿 `record.get(...)`。
    assert pack["account_id"] == "acc-1"
    assert pack["plan"] == "plus"
    assert pack["session_token_v2"] == "sess-a|||b"
    assert pack["jar"] == {"__cf_bm": "x"}
    assert pack["user_agent"] == "UA/1"
    assert pack["originator"] == "chatgpt.com"
    assert pack["version"] == 1
    # 可服务夹具必须显式绑定槽位及中继；不再返回可直连的凭据包。
    assert pack["proxy"] == "socks5h://proxy.test:1080"


def test_出口跟着号走(db):
    """同一个号的所有用户必须走同一个出口：一个号几分钟内从几个国家登录，
    是封号信号里最明显的那种。所以出口是**号的属性**，不是请求的。"""
    db.write_now(lambda c: c.execute(
        """INSERT INTO egress(egress_id, url, label, created_at)
           VALUES ('eg-1','socks5://warp:1080','warp',?)""", (clock.now(),)))
    add_account(db, "acc-1", egress_id="eg-1")
    _credential(db)
    pack = db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))
    assert pack["proxy"] == "socks5://warp:1080"


def test_换一版凭据是新增一行不是覆盖(db):
    """排查「这个号昨天还能用、今天不行了」，第一个要答的问题是
    「中间换过凭据吗」。覆盖掉那一行就永远答不了了。"""
    add_account(db, "acc-1")
    assert _credential(db, session_token="old") == 1
    assert _credential(db, session_token="new") == 2

    rows = db.read_now(lambda c: [dict(r) for r in c.execute(
        "SELECT version, session_token FROM account_credentials ORDER BY version")])
    assert [r["session_token"] for r in rows] == ["old", "new"]
    # 取的是最新那一版。
    assert db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))["version"] == 2


def test_服务配置版本和凭据版本分开报(db):
    """补档案/换代理只动 `binding_version`，凭据那一版不动。

    镜像按这两个数决定是否重建连接。只报凭据版本的话，给老号补档案这件事
    在镜像那里不可见——2026-10-18 实测：库里档案已经生成，页面却没有垫片，
    因为镜像一直用着建档前建好的那套连接。
    """
    add_account(db, "acc-1")
    _credential(db)
    pack = db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))
    assert pack["version"] == 1 and pack["binding_version"] == 0

    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET serving_revision=serving_revision+1"
        " WHERE account_id='acc-1'"))
    moved = db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1"))
    assert moved["version"] == 1, "凭据没有换，这一位不该动"
    assert moved["binding_version"] == 1


def test_额度按车上最小的车型分(db):
    """额度是账号的，按几个席位分是**这辆车**的属性：车上有一位 3 人车的
    乘客，这辆车就按 3 份分。号空着的时候还没有车型，按最大车型兜底。"""
    add_account(db, "acc-1")
    assert db.read_now(lambda c: accounts.quota_cap_on(c, "acc-1")) == accounts.ASSUMED_CAP

    seat_them(db, "acc-1", vehicle=5, seat="seat-1")
    assert db.read_now(lambda c: accounts.quota_cap_on(c, "acc-1")) == 5

    seat_them(db, "acc-1", vehicle=3, seat="seat-2")
    assert db.read_now(lambda c: accounts.quota_cap_on(c, "acc-1")) == 3, \
        "车上最小的车型才是这辆车能坐几个人"


def test_采过但什么都没采到_不算有凭据(db):
    """采集失败也会留一行。那一行不是凭据——放它过去，镜像会拿着一个空会话
    去上游，于是**每一个请求**都失败一次，而不是在池子门口答完。"""
    add_account(db, "acc-1")
    _credential(db, session_token="", jar={}, user_agent="")
    assert db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1")) is None


def test_只有cookie罐没有令牌也算有凭据(db):
    """令牌不必现成：镜像拿到 cookie 罐就能自己找上游换一个（`Gate.access_token`）。
    采集时只拿到罐子是常见情形，不该被当成没采到。"""
    add_account(db, "acc-1")
    _credential(db, session_token="", jar={"__Secure-next-auth.session-token": "fixture-session"})
    assert db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1")) is not None


@pytest.mark.parametrize("status", ["paused", "off"])
def test_下线的号不再发凭据(db, status):
    """**这是「把号下线」这条动作的生效方式。**

    镜像按 TTL 取包，拿到 404 就丢掉缓存并停用那个号——所以下线在几分钟内
    到达聊天，不需要重启镜像。判据留在业务站这一侧（而不是让镜像自己判断）：
    一个不该服务的号，连凭据都不该发出去。
    """
    add_account(db, "acc-1")
    _credential(db)
    assert db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1")) is not None

    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET status=? WHERE account_id='acc-1'", (status,)))
    assert db.read_now(lambda c: accounts.credentials_for_on(c, "acc-1")) is None


def test_再导一次会把号上的字段改过来(db):
    """重新导入是运营**纠正**一个号的方式。

    实测踩过：第一次导入之后补指纹，导入器打印了「指纹 chrome120」，库里却还是空的
    ——`INSERT OR IGNORE` 跳过了整条插入。而导入看起来是成功的，所以这个错会留到
    「镜像为什么不用这个指纹」被问到的那一刻。
    """
    add_account(db, "acc-1")
    assert db.read_now(lambda c: accounts.get_on(c, "acc-1"))["fingerprint"] == ""

    db.write_now(lambda c: accounts.add_on(c, "acc-1", fingerprint="chrome120",
                                           egress_id=None))
    row = db.read_now(lambda c: accounts.get_on(c, "acc-1"))
    assert row["fingerprint"] == "chrome120"


def test_再导一次不会把停用改回在用(db):
    """一份凭据不该把一个已经停用的号改回在用——那是运营状态，不是号的属性。"""
    add_account(db, "acc-1")
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET status='paused' WHERE account_id='acc-1'"))
    db.write_now(lambda c: accounts.add_on(c, "acc-1", fingerprint="chrome120"))
    row = db.read_now(lambda c: accounts.get_on(c, "acc-1"))
    assert row["status"] == "paused" and row["fingerprint"] == "chrome120"
