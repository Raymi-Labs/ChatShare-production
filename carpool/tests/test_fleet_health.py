"""号池体检：哪些号今天真的能进聊天。

这一份守的是一件**在本地库上看不出来的事**：号配好了不等于还能用。出网 IP 一变、
cookie 一过期，上游就回一个未登录的包，而 `accounts.status` 还是 `active`——
卖家照卖，买家点进聊天看到登录页。

三条判据，每一条都踩过一次才写下来：

  * **带的是会话 cookie，不是我们存下来的 bearer**（问错了问题，答案就是
    「全员健康」这种最坏的假象）；
  * **会话令牌要拆成 `.0`/`.1`**（整段塞进裸名字里，上游回未登录的包）；
  * **换到过期令牌不算死**（上游给老号发过期令牌，镜像不带它出网——只带 cookie 是 200）。
"""
from __future__ import annotations

import json

import pytest

from carpool import accounts, clock, fleet_health, ops
from carpool.db import Db
from carpool.offers import sync_on


@pytest.fixture
def live(tmp_path):
    """一个「线上库」：三个号，都有凭据，各带一个出口。"""
    db = Db(tmp_path / "live.db")
    db.migrate()
    db.write_now(sync_on)
    now = clock.now()
    for account_id in ("acc-alive", "acc-stale", "acc-dead"):
        db.write_now(lambda c, a=account_id: accounts.add_on(c, a, "plus", at=now))
        from tests.conftest import profile_account
        profile_account(db, account_id)
        db.write_now(lambda c, a=account_id: accounts.put_credentials_on(
            # 会话令牌里带上账号名：假 curl 就是靠它认出「这是哪个号」的
            # （配置里除了凭据没有别的身份信息，而这是对的——配置就是发出
            # 去的那份东西，不该为了测试往里塞标记）。
            c, a, session_token="sess-" + account_id, access_token="BEARER",
            jar={"cf_clearance": "c"}, user_agent="ua", originator="", at=now))
        db.write_now(lambda c, a=account_id: c.execute(
            """INSERT INTO egress(egress_id, url, label, max_accounts, state, created_at)
               VALUES ('g_' || ?, 'socks5h://u:p@1.1.1.1:1080', '', 3, 'active', ?)""",
            (a, now)))
        db.write_now(lambda c, a=account_id: c.execute(
            "UPDATE accounts SET egress_id='g_' || ? WHERE account_id=?", (a, a)))
    return db


def _run_with(live, monkeypatch, argv, replies):
    """把 curl 那一层换掉：按账号返回预设的响应。"""
    def fake_run(cfg: str):
        # 判据是页面：同一个号要按 URL 给两种答案（页面 / 会话端点）
        for marker, pair in replies.items():
            if marker in cfg:
                page, session = pair
                return page if "api/auth/session" not in cfg else session
        return 1, "", "没有预设这个账号"

    monkeypatch.setattr(fleet_health, "_curl", fake_run)
    # `settings` 是 frozen 的，改不了——而**这正是好事**：配置是进程级常量，
    # 测试要把库指到别处只有一条路，就是命令行参数。
    return fleet_health.main([*argv, "--db", str(live.path)])


def _jwt(exp: float) -> str:
    import base64
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


# **登录态的那一页里也有 `logged-out` 这个字符串**（它是 JS 包里的常量），
# 所以拿它当判据会把匿名页判成登录态。夹具照真页那样把它放进去，判据才被真的钉住。
SIGNED_IN_PAGE = ('<html><script>const x="logged-out";'
                  '{"session":{"user":{"id":"user-abc","email":"a@b.c",'
                  '"planType":"plus"}}}</script></html>')
ANON_PAGE = '<html><script>{"logged-out":true,"required":true}</script></html>'


def _page(body: str):
    return 0, body, ""


def _token(exp: float):
    return 0, json.dumps({"accessToken": _jwt(exp)}), ""


def _no_token():
    return 0, json.dumps({"user": None}), ""


# ---------------------------------------------------------------- 判据


def test_页面带账号数据才算能用():
    verdict, note = fleet_health._probe_one(
        {"jar": {}, "session_token_v2": "sess-" + "y" * 100},
        run=lambda cfg: _page(SIGNED_IN_PAGE))
    assert verdict == "alive" and "账号数据" in note


def test_页面匿名_但会话端点答得出令牌_是_api_only():
    """**这一条是整个工具存在的理由。** 它能开发送（走上游匿名档）、本地一切检查
    都过得去，而乘客看到的是一个没有历史的 ChatGPT——用户 2026-10-15 报的
    「会话已过期」就是这个。判据必须是页面渲染不渲染得出乘客的账号。"""
    verdict, note = fleet_health._probe_one(
        {"jar": {}, "session_token_v2": "sess-" + "y" * 100},
        run=lambda cfg: (_page(ANON_PAGE) if "api/auth/session" not in cfg
                         else _token(1)))
    assert verdict == "api-only"
    assert "页面匿名" in note and "令牌已过期" in note
    assert fleet_health.Probe("a", "plus", "paid", "active", 0, "有",
                              verdict, note).usable is False, "这种号不能卖"


def test_页面匿名_会话端点也不答_是死():
    verdict, _ = fleet_health._probe_one(
        {"jar": {}, "session_token_v2": "sess-" + "y" * 100},
        run=lambda cfg: (_page(ANON_PAGE) if "api/auth/session" not in cfg
                         else _no_token()))
    assert verdict == "dead"


def test_登录态的判据认的是账号数据():
    """`logged-out` 这个字符串两个变体里都有（它是 JS 里的常量），拿它判
    会把匿名页判成登录态——我第一版就是这么判错的，代价是一整轮排查的方向。"""
    assert fleet_health.page_signed_in(SIGNED_IN_PAGE) is True
    assert fleet_health.page_signed_in(ANON_PAGE) is False
    assert fleet_health.page_signed_in('<html>{"logged-out":true}') is False
    assert fleet_health.page_signed_in('<html>{"planType":"plus"}') is True
    assert fleet_health.page_signed_in('<html>{"id":"user-9"}') is True


def test_连不上不是死_是够不着():
    """出口挂了和号没了是两件事。混成一件会让人去重新收割一个其实活着的号。"""
    verdict, note = fleet_health._probe_one(
        {"jar": {}, "session_token_v2": "s"}, run=lambda cfg: (7, "", "Connection refused"))
    assert verdict == "unreachable" and "Connection refused" in note


# ---------------------------------------------------------------- 发出去的东西


def test_带的是会话令牌而不是存下来的_bearer():
    """探活要问的是「cookie 还能不能换出令牌」，不是「我们存的那个 bearer 还行不行」。

    真机上这两件事分开了：bearer 是收割时拿到的那一个，cookie 会话是另一套。
    第一版探活带的是 bearer，于是 24/25 报健康，而走进聊天是登录页。
    """
    cfg = fleet_health._curl_config({"jar": {"cf_clearance": "C"},
                                     "session_token_v2": "sess-" + "z" * 100,
                                     "access_token": "BEARER", "user_agent": "ua"})
    assert "session-token=z" in cfg
    assert "cf_clearance=C" in cfg, "身份类的 cookie 也要带"
    assert "BEARER" not in cfg, "存下来的 bearer 不能带上：它是另一套凭据，且可能已过期"


def test_会话令牌要拆成_0_和_1():
    """大于 4KB 的令牌上游是按 `.0`/`.1` 两个 cookie 读的。整段塞进裸名字里，
    上游回的是一个未登录的包——看起来像「会话死了」，其实只是发错了形状。"""
    cookies = fleet_health._session_cookies("sess-" + "a" * 3939 + "|||" + "b" * 700)
    assert cookies == {"__Secure-next-auth.session-token.0": "a" * 3939,
                       "__Secure-next-auth.session-token.1": "b" * 700}
    assert fleet_health._session_cookies("sess-" + "c" * 100) == {
        "__Secure-next-auth.session-token": "c" * 100}
    assert fleet_health._session_cookies("") == {}


def test_有出口就走出口():
    """出网 IP 是号的一部分：凭据就是从那几个出口挣来的。"""
    cfg = fleet_health._curl_config({"jar": {}, "session_token_v2": "sess-x",
                                     "proxy": "socks5h://u:p@1.1.1.1:1080"})
    assert 'proxy = "socks5h://u:p@1.1.1.1:1080"' in cfg


# ---------------------------------------------------------------- 报告与处置


def test_默认只报告_不动任何号(live, monkeypatch, capsys):
    code = _run_with(live, monkeypatch, [], {
        "token=acc-alive": (_page(SIGNED_IN_PAGE), _token(1_999_999_999)),
        "token=acc-stale": (_page(ANON_PAGE), _token(1)),
        "token=acc-dead": (_page(ANON_PAGE), _no_token())})
    out = capsys.readouterr().out
    assert code == 0
    assert "能用 1 个／3 个" in out, "只有页面渲染得出账号的才算能用"
    assert "api-only" in out
    assert "还在卖" in out, "要说清后果"

    state = live.read_now(lambda c: {r["account_id"]: r["status"] for r in c.execute(
        "SELECT account_id, status FROM accounts")})
    assert set(state.values()) == {"active"}, "一个都不该被改"
    assert live.read_now(lambda c: c.execute("SELECT COUNT(*) FROM ops_queue").fetchone()[0]) == 0


def test_加了开关才停用真的没会话的号(live, monkeypatch, capsys):
    _run_with(live, monkeypatch, ["--pause-dead"], {
        "token=acc-alive": (_page(SIGNED_IN_PAGE), _token(1_999_999_999)),
        "token=acc-stale": (_page(ANON_PAGE), _token(1)),
        "token=acc-dead": (_page(ANON_PAGE), _no_token())})
    capsys.readouterr()
    state = live.read_now(lambda c: {r["account_id"]: r["status"] for r in c.execute(
        "SELECT account_id, status FROM accounts")})
    assert state == {"acc-alive": "active", "acc-stale": "paused", "acc-dead": "paused"}, \
        "页面渲染不出账号的号都不该留在货架上"

    rows = live.read_now(lambda c: [dict(r) for r in c.execute(
        "SELECT kind, ref FROM ops_queue ORDER BY ref")])
    assert len(rows) == 2 and {r["ref"] for r in rows} == {"acc-stale", "acc-dead"}
    assert all(r["kind"] == ops.ACCOUNT_DEAD for r in rows)


def test_停用的号也说得出有没有凭据(live, monkeypatch, capsys):
    """`credentials_for_on` 对停用的号返回 None（设计如此：不该服务的号连凭据都不发），
    但把那个 None 当成「没收割过」会把人引到错的动作上——去采一个凭据一直都在的号。
    2026-10-15 就是这么看着两位真实客户坐的那辆车报「没有凭据」的。"""
    live.write_now(lambda c: c.execute(
        "UPDATE accounts SET status='paused' WHERE account_id IN ('acc-alive','acc-dead')"))
    live.write_now(lambda c: c.execute(
        "DELETE FROM account_credentials WHERE account_id='acc-dead'"))
    _run_with(live, monkeypatch, [], {
        "token=acc-alive": (_page(SIGNED_IN_PAGE), _token(1_999_999_999)),
        "token=acc-dead": (_page(ANON_PAGE), _no_token())})
    out = capsys.readouterr().out
    assert "库里有一份凭据" in out, "停用但采过的号要说清凭据在"
    assert "库里也没有凭据" in out, "没采过的号要说清没有"


def test_待办上的种类有中文名():
    from carpool import admin
    assert admin.queue_kind_label(ops.ACCOUNT_DEAD) != ops.ACCOUNT_DEAD
