"""出网点的规则层测试。

用一个本地假上游（同时冒充住宅出口：HTTP 代理会把请求行写成绝对 URL 发过来），
不碰真上游、不需要真账号。真实出口与真实限流行为不在这里验证。
"""
import asyncio
import itertools
import json
import threading
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from chatshare import clock, config
from chatshare.errors import AccountMisconfigured, Cooling
from chatshare.pool import accounts
from chatshare.upstream import client
from chatshare.upstream import fingerprint as fp_mod
from chatshare.upstream.gate import Gate, Outcome

TEST_URL = "http://chatgpt.test/backend-api/conversation"

# 每个测试一个独立的号；同一个库里两个号共用一个 account_id 会互相覆盖画像。
_seq = itertools.count(1)


# ---------------------------------------------------------------------------
# 假上游 / 假出口
# ---------------------------------------------------------------------------

class FakeUpstream:
    """既是上游又是出口：收到的是代理形式的绝对 URL，所以能看见出口有没有被用上。

    默认回答 200；测试用 reply = lambda record: (status, headers, body|chunk列表) 改写。
    body 是 bytes 时按 Content-Length 回，是 list 时按 chunked 分块回。
    """

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.reply = lambda record: (200, {"content-type": "application/json"}, b'{"ok":true}')
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # 测试输出保持干净
                pass

            def _serve(self):
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                record = {
                    "method": self.command,
                    "path": self.path,
                    "headers": {str(k).lower(): str(v) for k, v in self.headers.items()},
                    "body": body,
                }
                outer.requests.append(record)
                status, headers, payload = outer.reply(record)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                if isinstance(payload, list):
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for chunk in payload:
                        self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def upstream():
    server = FakeUpstream()
    yield server
    server.close()


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def run(flow):
    """跑一个协程，并在同一条事件循环里收掉连接池（会话绑定创建它的循环）。"""
    async def main():
        try:
            return await flow()
        finally:
            await client.close_sessions()
    return asyncio.run(main())


def _account(db, seed, egress_url, *, fingerprint=None, account_id=None):
    """建一个号，并把画像写进去（闸口读的就是这一列）。"""
    account_id = account_id or f"a_{next(_seq):019d}"
    account = seed(account_id=account_id, url=egress_url)
    fp = fingerprint if fingerprint is not None else fp_mod.generate(account)
    with db.write() as conn:
        conn.execute("UPDATE accounts SET fingerprint=? WHERE account_id=?",
                     (json.dumps(fp), account))
    # 池子里的号都有会话凭据（导入时写进去的），闸口放行时一并读给租约。
    # 客户端现在会拒绝**空凭据出网**（空手出门 = 拿服务器 IP 撞风控），
    # 所以这里必须给一条，否则测的就不是真实的租约。
    run(lambda: accounts.put_credential(db, account, "sess", "sess-test-token"))
    return account, fp


def _with_lease(db, account, work, kind="history"):
    """在真闸口给的租约里跑一段工作；正常结束按 ok 记账。"""
    async def flow():
        lease = await Gate(db).acquire(account, kind)
        try:
            return await work(lease)
        finally:
            await lease.release(Outcome("ok", detail="测试"))
    return run(flow)


# ---------------------------------------------------------------------------
# 出网：走租约给的出口与指纹
# ---------------------------------------------------------------------------

def test_请求走租约给的出口并带上画像头(db, seed, upstream):
    account, fp = _account(db, seed, upstream.url)

    async def work(lease):
        return await client.request(lease, "GET", TEST_URL)

    resp = _with_lease(db, account, work)
    assert resp.status == 200 and resp.body == b'{"ok":true}'

    sent = upstream.requests[0]
    assert sent["path"] == TEST_URL  # 绝对 URL 到达代理 = 确实从这条出口出去了
    expected = fp_mod.header_fields(fp)
    for name, value in expected.items():
        assert sent["headers"][name] == value
    # 画像字段没有漏成请求头
    assert "viewport" not in sent["headers"] and "canvas_hash" not in sent["headers"]


def test_调用方改不了设备身份但能带自己的业务头(db, seed, upstream):
    account, fp = _account(db, seed, upstream.url)

    async def work(lease):
        return await client.request(lease, "GET", TEST_URL, headers={
            "user-agent": "python-requests/2.31",     # 想冒充设备身份 → 被画像盖掉
            "authorization": "Bearer test-token",     # 业务头 → 原样带上
        })

    _with_lease(db, account, work)
    sent = upstream.requests[0]
    assert sent["headers"]["user-agent"] == fp["user-agent"]
    assert sent["headers"]["authorization"] == "Bearer test-token"


def test_两个号出网用的是各自租约里的画像(db, seed, upstream):
    first, fp_a = _account(db, seed, upstream.url)
    second, fp_b = _account(db, seed, upstream.url, fingerprint=fp_mod.generate("a_zzz0000000000000001"))

    async def work(lease):
        return await client.request(lease, "GET", TEST_URL)

    _with_lease(db, first, work)
    _with_lease(db, second, work)
    user_agents = [record["headers"]["user-agent"] for record in upstream.requests]
    assert user_agents == [fp_a["user-agent"], fp_b["user-agent"]]
    assert fp_a["oai-device-id"] != fp_b["oai-device-id"]


def test_json_body原样发出去(db, seed, upstream):
    account, _ = _account(db, seed, upstream.url)

    async def work(lease):
        return await client.request(lease, "POST", TEST_URL, json_body={"model": "auto", "n": 1})

    _with_lease(db, account, work)
    sent = upstream.requests[0]
    assert json.loads(sent["body"]) == {"model": "auto", "n": 1}
    assert sent["headers"]["content-type"].startswith("application/json")


def test_流式响应逐块交出来(db, seed, upstream):
    account, _ = _account(db, seed, upstream.url)
    chunks = [b'data: {"v":1}\n\n', b'data: {"v":2}\n\n', b"data: [DONE]\n\n"]
    upstream.reply = lambda record: (200, {"content-type": "text/event-stream"}, chunks)

    async def work(lease):
        resp = await client.request(lease, "POST", TEST_URL, stream=True)
        assert resp.status == 200
        assert resp.body is None  # 流式响应没有整段正文
        collected = [chunk async for chunk in resp.stream]
        await resp.aclose()       # 读完再关一次是安全的
        return collected

    collected = _with_lease(db, account, work)
    assert b"".join(collected) == b"".join(chunks)


# ---------------------------------------------------------------------------
# 出网：该拒绝的时候拒绝
# ---------------------------------------------------------------------------

def test_没有出口就拒绝出门(db, seed):
    """直连上游等于用服务器 IP 撞风控，宁可拒绝也不换出口。"""
    account, _ = _account(db, seed, "")

    async def work(lease):
        with pytest.raises(AccountMisconfigured, match="出口"):
            await client.request(lease, "GET", TEST_URL)

    _with_lease(db, account, work)


def test_画像缺impersonate就拒绝出门(db, seed):
    """没有 impersonate 就是 python-curl 的握手，等于自报家门。"""
    account, _ = _account(db, seed, "http://127.0.0.1:1080", fingerprint={"user-agent": "x"})

    async def work(lease):
        with pytest.raises(AccountMisconfigured, match="impersonate"):
            await client.request(lease, "GET", TEST_URL)

    _with_lease(db, account, work)


def test_连不上出口报网络错误(db, seed):
    account, _ = _account(db, seed, "http://127.0.0.1:1")  # 没有东西在听

    async def work(lease):
        with pytest.raises(client.UpstreamNetworkError):
            await client.request(lease, "GET", TEST_URL)
        return client.network_outcome(client.UpstreamNetworkError("boom"))

    outcome = _with_lease(db, account, work)
    assert outcome.verdict == "network_error"


# ---------------------------------------------------------------------------
# 结果分类（纯函数，不需要网络）
# ---------------------------------------------------------------------------

def test_429按限流记账_并带走退避秒数():
    outcome = client.classify(status=429, headers={"Retry-After": "120"})
    assert outcome.verdict == "rate_limited" and outcome.retry_after == 120


def test_429没有Retry_After也是限流():
    """上游有时不说等多久，那也不能当成功；冷却梯度由闸口定。"""
    outcome = client.classify(status=429, headers={})
    assert outcome.verdict == "rate_limited" and outcome.retry_after is None


def test_503带Retry_After按限流_不带按上游故障():
    assert client.classify(status=503, headers={"retry-after": "30"}).verdict == "rate_limited"
    assert client.classify(status=503, headers={}).verdict == "upstream_error"


def test_人机挑战按头标记识别():
    outcome = client.classify(status=403, headers={"cf-mitigated": "challenge"})
    assert outcome.verdict == "challenge"


def test_人机挑战也认正文里的标记():
    body = b'{"error": {"code": "turnstile_required"}}'
    assert client.classify(status=403, body=body).verdict == "challenge"


def test_鉴权失败():
    assert client.classify(status=401).verdict == "auth_failed"
    assert client.classify(status=403).verdict == "auth_failed"
    body = b'{"error": {"code": "account_deactivated"}}'
    assert client.classify(status=403, body=body).verdict == "auth_failed"


def test_上游故障不牵连账号():
    assert client.classify(status=500).verdict == "upstream_error"
    assert client.classify(status=502).verdict == "upstream_error"
    assert client.classify(status=400).verdict == "upstream_error"


def test_成功():
    assert client.classify(status=200).verdict == "ok"
    assert client.classify(status=204).verdict == "ok"


def test_200里的错误帧不算账号问题():
    """一次生成失败是这一次的事；号的健康由镜像层按「结果以浏览器为准」汇报。"""
    body = b'{"error": {"code": "rate_limited"}}'
    assert client.classify(status=200, body=body).verdict == "ok"


def test_套餐额度类标记不冷却账号():
    """chat_limit 是套餐额度用尽，不是号被限流——判成 429 会冷却一个好好的号。"""
    body = b'{"error": {"code": "chat_limit"}}'
    assert client.classify(status=200, body=body).verdict == "ok"
    assert client.classify(status=200, body=body).verdict != "rate_limited"


def test_正文不是JSON时不猜():
    assert client.classify(status=500, body=b"<html>gateway</html>").verdict == "upstream_error"


@pytest.mark.parametrize("raw, expected", [
    ("120", 120),
    ("0", None),
    ("-5", None),
    ("", None),
    ("Wed, 21 Oct 2099 07:28:00 GMT", None),   # 合法日期但还很远
    ("not a date", None),
])
def test_Retry_After解析(raw, expected):
    result = client.parse_retry_after({"Retry-After": raw})
    if raw == "Wed, 21 Oct 2099 07:28:00 GMT":
        assert result > 3600
    else:
        assert result == expected


def test_Retry_After支持HTTP日期():
    when = formatdate(clock.now_float() + 90, usegmt=True)
    result = client.parse_retry_after({"retry-after": when})
    assert 85 <= result <= 92


def test_Retry_After头名大小写不敏感且没有就是None():
    assert client.parse_retry_after({"RETRY-AFTER": "45"}) == 45
    assert client.parse_retry_after({"x-other": "1"}) is None
    assert client.parse_retry_after(None) is None


def test_响应对象的outcome用得上正文前缀(db, seed, upstream):
    """流式响应头部到达时还不知道正文；调用方把读到的那段前缀传进来再结算。"""
    account, _ = _account(db, seed, upstream.url)

    async def work(lease):
        return await client.request(lease, "GET", TEST_URL)

    resp = _with_lease(db, account, work)
    assert resp.outcome().verdict == "ok"


# ---------------------------------------------------------------------------
# 与闸口对接
# ---------------------------------------------------------------------------

def test_限流结果交回闸口后账号进入冷却(db, seed, upstream):
    account, _ = _account(db, seed, upstream.url)
    upstream.reply = lambda record: (429, {"retry-after": "600"}, b"{}")

    async def flow():
        lease = await Gate(db).acquire(account, "generate")
        resp = await client.request(lease, "POST", TEST_URL)
        await lease.release(resp.outcome())
        return resp

    resp = run(flow)
    assert resp.outcome().verdict == "rate_limited"

    async def again():
        return await Gate(db).acquire(account, "generate")

    with pytest.raises(Cooling):
        run(again)
    assert config.settings.cooldown_429 > 0  # 冷却时长来自闸口配置，不是客户端


# ---------------------------------------------------------------- WebSocket 出网


class _FakeWsContext:
    """假的 ws_connect 返回物：够验证「走的是租约的会话」就行。"""

    def __init__(self, *, fails: bool = False):
        self.fails = fails
        self.entered = False

    async def __aenter__(self):
        if self.fails:
            raise RuntimeError("握手被拒")
        self.entered = True
        return type("Ws", (), {"send": _noop, "recv": _noop, "close": _noop})()

    async def __aexit__(self, *exc):
        return False


async def _noop(*args, **kwargs):
    return None


class _EmptyJar:
    """空的 cookie jar，形状对齐 curl_cffi 那一份。"""

    def items(self):
        return {}

    def set(self, *args, **kwargs):
        return None


def _lease(account_id="a_1", *, egress="http://127.0.0.1:1080",
           impersonate="chrome136", credentials=None):
    """一个租约。

    **默认带一条会话凭据**：闸口放行时凭据、出口、指纹是一起读好的，所以真实的
    租约不可能没有凭据。客户端现在会拒绝空凭据出网（空手出门等于拿服务器 IP
    撞风控），所以「没有凭据」必须由测试显式说出来（`credentials={}`）。
    """
    from chatshare.upstream.gate import Lease
    return Lease(account_id=account_id, kind="history", user_id=None,
                 egress_url=egress,
                 fingerprint={"impersonate": impersonate, "user-agent": "UA"},
                 _gate=None,
                 credentials={"sess": "sess-test-token"} if credentials is None
                 else credentials)


def test_socket_走的是租约的出口与指纹(monkeypatch):
    """**socket 与 HTTP 必须同一份画像。** 换一套 TLS 栈等于让上游看到
    同一个号有两副面孔——那正是风控要找的信号。"""
    from chatshare.upstream import client as c

    seen = {}

    def fake_session(account_id, egress_url, impersonate):
        seen.update(account_id=account_id, egress_url=egress_url,
                    impersonate=impersonate)
        return type("S", (), {
            "ws_connect": lambda self, url, **kw: _FakeWsContext(),
            "close": _noop,
            # 真 AsyncSession 有 cookie jar；socket 那条路也要带整包 cookie，
            # 所以假会话必须有一份，否则测的就不是真实的会话形状。
            "cookies": _EmptyJar(),
        })()

    monkeypatch.setattr(c, "_session", fake_session)
    run(lambda: c.connect_socket(_lease(), "wss://ws.chatgpt.com/x"))

    assert seen == {"account_id": "a_1", "egress_url": "http://127.0.0.1:1080",
                    "impersonate": "chrome136"}


def test_没有画像不许开_socket():
    """和 HTTP 那条路同一条规矩：没有 impersonate 就是自报家门。"""
    from chatshare.upstream import client as c

    with pytest.raises(AccountMisconfigured, match="impersonate"):
        run(lambda: c.connect_socket(_lease(impersonate=""), "wss://ws.chatgpt.com/x"))


def test_没有出口不许开_socket():
    from chatshare.upstream import client as c

    with pytest.raises(AccountMisconfigured, match="出口"):
        run(lambda: c.connect_socket(_lease(egress=""), "wss://ws.chatgpt.com/x"))


def test_握手被拒如实抛而不是假装连上(monkeypatch):
    from chatshare.upstream import client as c

    monkeypatch.setattr(c, "_session", lambda *a, **kw: type("S", (), {
        "ws_connect": lambda self, url, **kw: _FakeWsContext(fails=True),
        "close": _noop,
        "cookies": _EmptyJar(),
    })())

    with pytest.raises(c.UpstreamNetworkError, match="握手失败"):
        run(lambda: c.connect_socket(_lease(), "wss://ws.chatgpt.com/x"))


# ---------------------------------------------------------------------------
# 整包 cookie（对齐 v1 的 frontend_sync：会话 + 设备身份 + 放行票据）
# ---------------------------------------------------------------------------

def test_出网带的是整包cookie而不是一条(db, seed, upstream):
    """**这是「页面看着在、发消息毫无反应」那个故障的修复点。**

    上游认的是一个**整包**：会话令牌 + 设备身份（`oai-did`）+ Cloudflare 放行票据
    （`cf_clearance`）。只发会话令牌，一部分请求会被回一张挑战页
    （`cf-mitigated: challenge`，实测 8.9KB），前端把它渲染成匿名态。

    两条来源都必须带上：我们自己存的 `sess`，和**上游下发给我们的** `jar`。
    """
    account, _ = _account(db, seed, upstream.url)
    with db.write() as conn:
        conn.execute("DELETE FROM account_credentials WHERE account_id=?", (account,))
    run(lambda: accounts.put_credential(db, account, "sess", "sess-real-session"))
    run(lambda: accounts.put_credential(
        db, account, "jar",
        json.dumps({"cf_clearance": "clearance-value", "oai-did": "device-value"})))

    async def work(lease):
        return await client.request(lease, "GET", TEST_URL)

    _with_lease(db, account, work)
    sent = upstream.requests[0]["headers"]["cookie"]
    assert "__Secure-next-auth.session-token=real-session" in sent, "存的是 sess- 形态，发出去要剥掉"
    assert "sess-real-session" not in sent, "存储前缀不能出门"
    assert "cf_clearance=clearance-value" in sent, "上游给的放行票据要带上"
    assert "oai-did=device-value" in sent, "设备身份要带上"


def test_调用方塞的cookie被丢掉(db, seed, upstream):
    """cookie 只由客户端按租约构造。让调用点自己决定带什么，就是同一个口径写 N 遍。"""
    account, _ = _account(db, seed, upstream.url)

    async def work(lease):
        return await client.request(lease, "GET", TEST_URL,
                                    headers={"cookie": "别的会话=1"})

    _with_lease(db, account, work)
    sent = upstream.requests[0]["headers"]["cookie"]
    assert "别的会话" not in sent
    assert "test-token" in sent, "带的是租约里那条"


def test_不要凭据的请求就不带cookie(db, seed, upstream):
    """静态资源与上传代发**不需要身份**：多送一份凭据出门就多一个泄漏面，
    而 CDN 对带会话 cookie 的请求直接 403。"""
    account, _ = _account(db, seed, upstream.url)

    async def work(lease):
        return await client.request(lease, "GET", TEST_URL, with_credentials=False)

    _with_lease(db, account, work)
    assert "cookie" not in upstream.requests[0]["headers"]


def test_没有任何凭据的号拒绝出网(db, seed, upstream):
    """空手出门不是「一次失败的请求」，是拿服务器 IP 撞风控——而两者在日志里
    长得一模一样。宁可在这里拒绝。"""
    account, _ = _account(db, seed, upstream.url)
    with db.write() as conn:
        conn.execute("DELETE FROM account_credentials WHERE account_id=?", (account,))

    async def work(lease):
        return await client.request(lease, "GET", TEST_URL)

    from chatshare.errors import AccountUnavailable
    with pytest.raises(AccountUnavailable):
        _with_lease(db, account, work)
    assert upstream.requests == []


def test_换票拿到的新cookie会进jar并累计(db, seed, upstream):
    """**这是「整包」能自愈的地方**：上游在响应里 `Set-Cookie` 什么，jar 就收什么，
    下一枪自动带上。快照任务（`pool/session_jar`）把它写回库，重启之后还在。

    jar 必须在**同一条事件循环里**读：连接池按循环隔离，`run()` 收尾会把它清掉
    （生产是单循环单进程，不存在这个问题）。
    """
    account, _ = _account(db, seed, upstream.url)
    upstream.reply = lambda record: (200, {"content-type": "application/json",
                                           "set-cookie": "cf_clearance=fresh; Path=/"},
                                     b'{"ok":true}')
    seen = {}

    async def work(lease):
        await client.request(lease, "GET", TEST_URL)
        seen.update(client.jar_of(account))

    _with_lease(db, account, work)
    assert seen.get("cf_clearance") == "fresh"
