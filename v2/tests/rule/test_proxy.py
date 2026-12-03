"""代理核心的规则层测试（方案 3.3 / 3.4）。

这里的断言按「泄漏会怎么复发」写，不按代码分支写。最要紧的一条是：
**放行名单拒绝时，一次网络请求都不许发出。**
"""
import asyncio
import json

import pytest

from chatshare import config
from chatshare.mirror import proxy
from chatshare.pool import accounts
from chatshare.upstream.client import Upstream, UpstreamNetworkError
from chatshare.upstream.gate import Gate


def run(coro):
    return asyncio.run(coro)


class FakeUpstream:
    """假上游。记录每一次出网，测试据此断言「有没有发出去」。"""

    def __init__(self, *, status=200, body=b"{}", headers=None):
        self.calls: list[dict] = []
        self.status = status
        self.body = body
        self.headers = headers or {"content-type": "application/json"}
        self.raise_network = False
        # 按路径给不同应答。空表示所有路径都用上面那套默认值。
        self.by_path: dict[str, tuple] = {}

    async def __call__(self, lease, method, url, *, headers=None, json_body=None,
                       stream=False, timeout=None, with_credentials=True):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}),
                           "json": json_body, "stream": stream,
                           "with_credentials": with_credentials})
        if self.raise_network:
            raise UpstreamNetworkError("连接被重置")
        for fragment, (status, headers, body) in self.by_path.items():
            if fragment in url:
                return Upstream(status=status, headers=headers, body=body)
        return Upstream(status=self.status, headers=self.headers, body=self.body)


@pytest.fixture
def upstream(monkeypatch):
    fake = FakeUpstream()
    monkeypatch.setattr(proxy.client, "request", fake)
    return fake


@pytest.fixture
def account(db, seed):
    """一个有凭据的号。"""
    account_id = seed()
    run(accounts.put_credential(db, account_id, "sess", "upstream-session-secret"))
    return account_id


# ---------------------------------------------------------------- 页面

def test_被拒的页面一次网络请求都不发(db, account, upstream):
    """这条路径就是 2026-09-30 确认泄漏的那条。放行名单拒绝时，
    连连接都不该建——「先取回来再想办法清洗」正是旧系统出事的方式。"""
    response = run(proxy.fetch_page(db, Gate(db), account_id=account,
                                    owner_id="u_1", path="/codex", exclusive=False))
    assert response.status == 404
    assert upstream.calls == []


def test_没列过的页面也不发请求(db, account, upstream):
    run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                         path="/labs/whatever", exclusive=True))
    assert upstream.calls == []


def test_页面里的凭据被清掉(db, account, upstream):
    upstream.body = (
        '<html><body><script id="client-bootstrap" type="application/json">'
        '{"session":{"accessToken":"real-access-token","sessionToken":"real-session-token",'
        '"user":{"id":"user-real","email":"owner@example.com"}}}</script></body></html>'
    ).encode()

    response = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                    path="/", exclusive=False))
    assert b"real-access-token" not in response.body
    assert b"real-session-token" not in response.body
    assert b"owner@example.com" not in response.body


def test_官方域名被改写到本站(db, account, upstream):
    """不改写浏览器就会去直连官方——而用户连不上官方，这正是他付费的原因。"""
    upstream.body = b'<html><body><a href="https://chatgpt.com/settings">x</a></body></html>'

    response = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                    path="/", exclusive=False))
    assert b"chatgpt.com" not in response.body
    assert config.settings.chat_origins["plus"].encode() in response.body


def test_页面不许被中间层缓存(db, account, upstream):
    """页面里有账号身份。被缓存一次，下一个用户就看到了。"""
    response = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                    path="/", exclusive=False))
    assert "no-store" in response.headers["cache-control"]


def test_页面里注入了策略脚本(db, account, upstream):
    response = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                    path="/", exclusive=False))
    assert b"data-chatshare-inject" in response.body


# ---------------------------------------------------------------- 接口

def _forward(db, account, path, *, exclusive=False, method="GET", body=b"",
             headers=None, owner="u_1", **kwargs):
    return run(proxy.forward_api(db, Gate(db), account_id=account, owner_id=owner,
                                 path=path, method=method, headers=headers or {},
                                 body=body, exclusive=exclusive, **kwargs))


def test_没有默认转发(db, account, upstream):
    """旧系统的方向是「不在拦截表里就转发」。这是那次泄漏的根因。"""
    response = _forward(db, account, "backend-api/some/new/thing")
    assert response.status == 404
    assert upstream.calls == []


@pytest.mark.parametrize("path", [
    "backend-api/checkout_pricing_config/configs/US",
    "backend-api/pageConfigs/billing",
    "backend-api/amphora/notifications",
    "backend-api/onboarding/recommendations",
    "backend-api/aip/first-party/eligibility",
])
def test_要钱的接口两种档位都不转发(db, account, upstream, path):
    """规则是「凡是要求用户向官方付费的内容都不出现在我们的页面里」，
    与几个人共用这个号无关，所以独享也一样拦。"""
    assert _forward(db, account, path).status == 403
    assert _forward(db, account, path, exclusive=True).status == 403
    assert upstream.calls == []


def test_本地应答的接口不转发(db, account, upstream):
    """上游的历史列表是整号所有人的，转发出去等于把同车别人的标题列出来。"""
    response = _forward(db, account, "backend-api/conversations")
    assert response.status == 200
    assert json.loads(response.body) == []
    assert upstream.calls == []


def test_会话接口不下发上游令牌(db, account, upstream):
    """上游这个接口返回的是账号持有者的登录令牌。下发出去等于送出免费续期。"""
    response = _forward(db, account, "api/auth/session")
    payload = json.loads(response.body)
    assert payload["accessToken"] == ""
    assert payload["sessionToken"] == ""
    assert payload["refreshToken"] == ""
    assert upstream.calls == []


def test_下发的响应头是白名单(db, account, upstream):
    """删几个下发其余的话，`set-cookie` 漏一个就是一条凭据。"""
    upstream.headers = {
        "content-type": "application/json",
        "set-cookie": "__Secure-next-auth.session-token=leaked",
        "x-upstream-token": "leaked",
        "content-length": "999",
    }
    response = _forward(db, account, "backend-api/models")
    assert "set-cookie" not in response.headers
    assert "x-upstream-token" not in response.headers
    # 正文被投影过，长度已经不是原来那个数——留着一个错的长度比不给更危险
    assert "content-length" not in response.headers


def test_转发的请求不带浏览器身份头也不带调用方给的cookie(db, account, upstream):
    """**cookie 只由客户端构造**（它按租约拼整包：会话令牌 + 上游下发的设备身份与
    放行票据）。调用方塞进来的 cookie 一律丢掉——不然就等于让每个调用点自己决定
    「这次带哪些凭据」，而那是同一个口径写 N 遍的老毛病。

    「请求确实带上了账号的凭据」由 `tests/rule/test_client.py` 在真正出网那一层盯。"""
    _forward(db, account, "backend-api/models",
             headers={"user-agent": "Mozilla/5.0 (用户的浏览器)", "cookie": "我们的会话=1",
                      "x-custom": "业务头"})
    sent = upstream.calls[0]["headers"]
    assert "cookie" not in sent, "客户端之外不许拼 cookie"
    # 画像头由客户端写入，调用方盖不掉设备身份
    assert "user-agent" not in sent
    assert sent["x-custom"] == "业务头"


def test_响应正文里的身份被投影(db, account, upstream):
    """拼车档：身份被换成合成值，接口名单之外的字段直接丢掉。"""
    upstream.body = json.dumps({
        "id": "user-real", "email": "owner@example.com", "name": "Real Owner",
        "email_domain_type": "business", "internal_notes": "运营备注",
    }).encode()

    response = _forward(db, account, "backend-api/me")
    payload = json.loads(response.body)
    assert "email" not in payload, "拼车档不留持有者邮箱"
    assert "internal_notes" not in payload
    assert payload["email_domain_type"] == "business"


def test_独享档保留身份但清凭据(db, account, upstream):
    """用户 2026-09-30：独享连身份都不用遮挡，只要他不能乱改。
    但凭据仍然清——号回收再分配后，上一任的令牌能读下一任的对话。"""
    upstream.body = json.dumps({
        "email": "owner@example.com", "name": "Real Owner",
        "internal_notes": "运营备注", "accessToken": "leaked-token",
    }).encode()

    response = _forward(db, account, "backend-api/me", exclusive=True)
    payload = json.loads(response.body)
    assert payload["email"] == "owner@example.com", "独享要看得到自己租的是哪个号"
    assert payload["internal_notes"] == "运营备注", "独享不做字段收窄"
    assert payload["accessToken"] == ""


def test_别人的文件取不到_而且一次网络请求都不发(db, account, upstream):
    """上游的下载地址**只认账号、不认人**：同一个号上 A 的文件，B 拿到编号就能取。

    这一段曾经只在注释里声称「下载路径是默认拒绝的（files.assert_owned）」，
    而那个函数从来没被调用过。注释里的保护不是保护——这条测试钉住它。
    """
    from chatshare.mirror import files
    run(files.register_generated(db, "u_2", account, ["img-1"]))

    response = _forward(db, account, "backend-api/files/img-1/download")

    assert response.status == 404, "不是他的文件就是 404，不是 403"
    assert upstream.calls == [], "校验不过就不该出网"


def test_登记过的文件自己能取(db, account, upstream):
    from chatshare.mirror import files
    run(files.register_generated(db, "u_1", account, ["img-1"]))

    response = _forward(db, account, "backend-api/files/img-1/download")

    assert response.status == 200
    assert upstream.calls, "校验过了才转发"


def test_上传地址被换成一个不透明句柄(db, account, upstream):
    """上游返回的 `upload_url` 是**带签名的可写地址**：拿到它就能往这个账号里塞东西。

    而且它通常在另一个域（`*.oaiusercontent.com`），用户连不上——所以不换掉的话，
    上传不是「不安全」，是**根本传不上去**，页面只会卡在那里转圈。
    """
    real = "https://files.oaiusercontent.com/abc?sig=SECRET-SIGNATURE"
    upstream.body = json.dumps({"file_id": "file-9", "upload_url": real}).encode()

    response = _forward(db, account, "backend-api/files", method="POST")

    payload = json.loads(response.body)
    assert "SECRET-SIGNATURE" not in response.body.decode(), "真地址绝不能下发"
    assert "oaiusercontent.com" not in response.body.decode()
    assert payload["upload_url"].endswith("/upload/" + payload["upload_url"].rsplit("/", 1)[-1])
    assert payload["upload_url"].startswith(config.settings.chat_origins["plus"])

    # 句柄落在库里，而且归发起这次请求的那个人。
    handle = payload["upload_url"].rsplit("/", 1)[-1]
    target, acct = run(__import__("chatshare.mirror.files", fromlist=["x"])
                       .relay_target(db, handle, "u_1"))
    assert target == real and acct == account


def test_没有上传地址的响应原样返回(db, account, upstream):
    """有些响应没有 `upload_url`（比如列表）。不该为了统一而给它编一个。"""
    upstream.body = json.dumps({"items": []}).encode()
    response = _forward(db, account, "backend-api/files", method="POST")
    assert json.loads(response.body) == {"items": []}


def test_网络失败按网络异常记账而不是成功(db, account, upstream):
    """不许把「不知道结果」写成成功。"""
    upstream.raise_network = True
    with pytest.raises(UpstreamNetworkError):
        _forward(db, account, "backend-api/models")

    with db.read() as conn:
        verdicts = [r[0] for r in conn.execute(
            "SELECT verdict FROM health_events WHERE account_id=?", (account,))]
    assert "ok" not in verdicts


def test_没有凭据的号在出网那一层被拒绝(db, seed, upstream):
    """这条规则搬到了客户端：**只有那里知道这次到底会不会空手出门**。
    调用方（如本测试的假客户端）看不出区别，所以判定留在 `client.request` 里，
    由 `tests/rule/test_client.py` 盯。"""
    account_id = seed("a_nocreds000000000001")
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM account_credentials WHERE account_id=?",
                            (account_id,)).fetchone()[0] == 0


# ---------------------------------------------------------------- 流式

def _split_events(chunks):
    """把一个 SSE 流拆成任意小段。真实网络就是这么送的。"""
    async def gen():
        for chunk in chunks:
            yield chunk
    return gen()


def test_流式按事件边界清洗跨段的内容():
    """SSE 的一个事件会被 TCP 拆成任意小段。逐段做字符串替换会把跨段的模式漏掉。"""
    stream = _split_events([
        b'data: {"user":{"ema',
        b'il":"owner@example.com"},"sessionToken":"lea',
        b'ked"}\n\n',
    ])

    out = b""
    async def collect():
        nonlocal out
        async for chunk in proxy._scrub_stream(stream, "u_1", "a_1", exclusive=False):
            out += chunk
    run(collect())

    assert b"owner@example.com" not in out
    assert b"leaked" not in out
    assert out.endswith(b"\n\n"), "事件分隔必须保留，否则前端解析不了"


def test_流式保留不是JSON的行():
    """`data: [DONE]` 和 `event:` 行不是 JSON，硬解析会把它弄坏。"""
    stream = _split_events([b"event: delta\ndata: [DONE]\n\n"])
    out = b""
    async def collect():
        nonlocal out
        async for chunk in proxy._scrub_stream(stream, "u_1", "a_1", exclusive=False):
            out += chunk
    run(collect())
    assert out == b"event: delta\ndata: [DONE]\n\n"


# ---------------------------------------------------------------- 地址改写

def test_地址改写覆盖脚本与长连接():
    html = ('<script src="https://chatgpt.com/x.js"></script>'
            'new WebSocket("wss://chatgpt.com/ws")')
    out = proxy.rewrite_addresses(html, chat_origin="https://plus.chatshare.tv")
    assert "chatgpt.com" not in out
    assert "https://plus.chatshare.tv/x.js" in out
    assert "wss://plus.chatshare.tv/ws" in out


def test_资源里的官方域名也换成本站(db, account, upstream, tmp_path, monkeypatch):
    """**线上漏掉的正是这一条**：页面换了域名，它加载的 JS 没换。

    官方前端的接口基址是按 `location.origin` 选的（bundle 里写着
    `location.origin===「https://chatgpt.com」||…`），不成立时它改用写死的官方域名，
    于是心跳 `POST https://chatgpt.com/backend-api/sentinel/heartbeat` 直接打到官方去。
    跨域预检失败（`RequestError: Failed to fetch`），生成卡死，回答永远是空的——
    页面上用户那一句在、助手那一条空白。实测就是这样。
    """
    from dataclasses import replace
    monkeypatch.setattr(config, "settings", replace(config.settings, data_dir=tmp_path))
    upstream.headers = {"content-type": "application/javascript"}
    upstream.body = (b'const base="https://chatgpt.com";'
                     b'post(base+"/backend-api/sentinel/heartbeat")')

    result = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                  path="/cdn/assets/x.js", exclusive=False))

    assert b"https://chatgpt.com" not in result.body
    assert b'const base="https://plus.chatshare.tv"' in result.body


def test_缓存里留的是原样字节换域名在每次下发时做(db, account, upstream, tmp_path, monkeypatch):
    """资源是按内容哈希命名的构建产物，缓存一份给所有档位共用。

    换成的目标域名是按访问域名定的（plus / pro 不同），所以**不能在缓存里落改写后的
    字节**——那会把先来的那个域名烤进去。缓存留原样，下发时再换。
    """
    from dataclasses import replace
    monkeypatch.setattr(config, "settings", replace(config.settings, data_dir=tmp_path))
    upstream.headers = {"content-type": "application/javascript"}
    upstream.body = b'const base="https://chatgpt.com"'

    run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                         path="/cdn/assets/y.js", exclusive=False))
    cached = proxy._asset_paths("/cdn/assets/y.js")[0].read_bytes()
    assert b"https://chatgpt.com" in cached, "缓存里必须是上游原样的字节"

    again = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                 path="/cdn/assets/y.js", exclusive=False))
    assert b"https://chatgpt.com" not in again.body, "从缓存下发的那次也要换"


def test_二进制资源不做字符串替换(db, account, upstream, tmp_path, monkeypatch):
    """图片、字体里不会有官方域名；对着几 MB 的二进制做替换纯属浪费。"""
    from dataclasses import replace
    monkeypatch.setattr(config, "settings", replace(config.settings, data_dir=tmp_path))
    upstream.headers = {"content-type": "image/png"}
    upstream.body = b"\x89PNG\r\n\x1a\nhttps://chatgpt.com"

    result = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                  path="/cdn/assets/p.png", exclusive=False))

    assert result.body == upstream.body


def test_解不开的字节原样下发(db, account, upstream, tmp_path, monkeypatch):
    """`errors="replace"` 会把不认识的字节写成 U+FFFD——那等于我们亲手改坏一个好文件。"""
    from dataclasses import replace
    monkeypatch.setattr(config, "settings", replace(config.settings, data_dir=tmp_path))
    upstream.headers = {"content-type": "application/javascript"}
    upstream.body = b"const s='\xff\xfe'; // https://chatgpt.com"

    result = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                  path="/cdn/assets/z.js", exclusive=False))

    assert result.body == upstream.body


def test_功能接口的401不作账号判定(db, account, upstream):
    """**这是线上抓到的，而且它一个人就能让产品不可用。**

    页面一加载会打二十来个 `backend-api` 接口，其中一批天生就 401/403
    （功能没开、地区不支持、套餐不含）。把它们当成「这个号的凭据死了」，
    一次页面加载就把车判繁忙 15 分钟——用户下一次点击是「服务繁忙」，
    而同一秒里二十来个结论互相覆盖，状态卡在正常与繁忙之间来回跳。
    """
    upstream.status = 401
    upstream.headers = {"content-type": "application/json"}
    upstream.body = b'{"detail":"Unauthorized"}'

    run(proxy.forward_api(db, Gate(db), account_id=account, owner_id="u_1",
                          path="backend-api/celsius/ws/user", method="GET",
                          headers={}, body=b"", exclusive=False))

    card = run(accounts.health_of(db, account))
    assert card.status == "normal", "功能接口 401 不该动账号状态"


def test_自己是谁这个接口的401要作数(db, account, upstream):
    """`/backend-api/me` 就是问「我是谁」——答不上来只有一个原因。

    这条留着，是为了别把上一条修成「什么 401 都不管」：被动路径仍然要能
    发现凭据真的死了，不然一个死会话能继续接客到下一次探活（6 小时）。
    """
    upstream.status = 401
    upstream.headers = {"content-type": "application/json"}
    upstream.body = b'{"detail":"Unauthorized"}'

    run(proxy.forward_api(db, Gate(db), account_id=account, owner_id="u_1",
                          path="backend-api/me", method="GET",
                          headers={}, body=b"", exclusive=False))

    card = run(accounts.health_of(db, account))
    assert card.status == "busy"
    assert "401" in card.reason


def test_正文点了名的账号问题仍然作数(db, account, upstream):
    """裸状态码不作数，但上游**点名说**这个账号停了，那就是账号的事。"""
    upstream.status = 403
    upstream.headers = {"content-type": "application/json"}
    upstream.body = b'{"error":{"code":"account_deactivated"}}'

    run(proxy.forward_api(db, Gate(db), account_id=account, owner_id="u_1",
                          path="backend-api/celsius/ws/user", method="GET",
                          headers={}, body=b"", exclusive=False))

    card = run(accounts.health_of(db, account))
    assert card.status == "busy"
    assert "account_deactivated" in card.reason


def test_会话应答的身份与页面启动数据一致(db, account, upstream):
    """**这条是「发消息没反应」的最后一环。**

    官方前端把 `/api/auth/session` 当「我是谁」，再拿它和页面启动数据里的身份对；
    对不上就认为账号过期，带着 `?refresh_account=true` 重载，整页渲染成**匿名态**——
    页面看着还在，发消息一点反应都没有。以前这里回的是空身份（`"id": ""`），
    等于直接告诉前端「没登录」。

    所以这一条盯的是**两处必须是同一份身份**，不是「字段非空」。
    """
    from chatshare.mirror.identity import synthetic_identity

    upstream.body = (b'<html><body><script id="client-bootstrap" type="application/json">'
                     b'{"session":{"user":{"id":"user-real","email":"owner@example.com"}}}'
                     b'</script></body></html>')
    expected = synthetic_identity("u_1", account)

    page = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                path="/", exclusive=False))
    import re as _re
    boot = json.loads(_re.search(rb'id="client-bootstrap"[^>]*>(.*?)</script>',
                                 page.body, _re.DOTALL).group(1))

    session = json.loads(_forward(db, account, "api/auth/session").body)

    assert boot["session"]["user"]["id"] == expected["id"]
    assert session["user"]["id"] == expected["id"], "会话应答必须与页面同一份身份"
    assert session["user"]["email"] == expected["email"]
    assert session["expires"], "空 expires 就是「已过期」"


def test_独享档的会话转发上游但不下发令牌(db, account, upstream):
    """独享不遮身份（方案 3.3），页面启动数据里就是持有者的真实身份——
    本地合成一个假的会与它对不上。所以独享转发上游，而**令牌在投影里被清空**。"""
    upstream.body = json.dumps({
        "user": {"id": "user-real", "email": "owner@example.com"},
        "accessToken": "leaked-access", "sessionToken": "leaked-session",
        "refreshToken": "leaked-refresh",
    }).encode()

    response = _forward(db, account, "api/auth/session", exclusive=True)

    payload = json.loads(response.body)
    assert payload["user"]["email"] == "owner@example.com", "独享保留身份"
    assert payload["accessToken"] == ""
    assert payload["sessionToken"] == ""
    assert payload["refreshToken"] == ""


def test_自己是谁这个接口不能漏持有者编号(db, account, upstream):
    """**这是线上抓到的，而且它一个人就能让产品不可用。**

    `/backend-api/me` 的顶层 `id` 是持有者的真实编号（`ua-…`）。裸 `id` 的按容器
    判断只认 `user`/`account` 这些父键，顶层这个漏了——于是既泄漏了持有者编号，
    又让前端把账号判成过期：它拿这里的身份与页面启动数据里的合成身份一比，
    对不上就重载成**匿名态**，页面看着还在，发消息毫无反应。
    """
    from chatshare.mirror.identity import synthetic_identity

    upstream.body = json.dumps({
        "id": "ua-44c3740c-b31a-4d85-9bbd-ad5aab6c5967",
        "email": "owner@example.com", "created": 1790758449,
        "email_domain_type": "unknown",
    }).encode()

    payload = json.loads(_forward(db, account, "backend-api/me").body)
    expected = synthetic_identity("u_1", account)

    assert payload["id"] == expected["id"], "必须是合成身份，不是持有者编号"
    assert "ua-44c3740c" not in json.dumps(payload)
    assert payload["email_domain_type"] == "unknown", "其余留下的字段照常"


def test_独享档的自己是谁仍然是持有者的(db, account, upstream):
    """独享不遮身份：把这个也换成合成值就违反了「独享像自己的号」。"""
    upstream.body = json.dumps({"id": "ua-real", "email_domain_type": "unknown"}).encode()

    payload = json.loads(_forward(db, account, "backend-api/me", exclusive=True).body)

    assert payload["id"] == "ua-real"


def test_人机挑战不许当成页面下发(db, account, upstream):
    """**这是「页面看着在、发消息毫无反应」的直接修复。**

    上游回的是**一张 Cloudflare 挑战页**（8.9KB，带 `cf-mitigated: challenge`），
    状态码可能是 200——所以「status != 200 就当失败」挡不住它。以前它被原样交给
    浏览器，前端在里面找不到会话，就渲染成**匿名态**：看着像能用，实际发不出话。
    """
    upstream.status = 200
    upstream.headers = {"content-type": "text/html", "cf-mitigated": "challenge"}
    upstream.body = b"<html>just a moment...</html>"

    result = run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                                  path="/", exclusive=False))

    assert result.status == 503
    assert b"just a moment" not in result.body, "挑战页的字节一个字都不许下发"
    assert "retry-after" in result.headers


def test_人机挑战不许当成接口应答下发(db, account, upstream):
    """同一条规矩在接口那条路上。挑战页是 HTML，前端拿它当 JSON 解会渲染成「未登录」。"""
    upstream.status = 200
    upstream.headers = {"content-type": "text/html", "cf-mitigated": "challenge"}
    upstream.body = b"<html>just a moment...</html>"

    response = _forward(db, account, "backend-api/models")

    assert response.status == 503
    assert b"just a moment" not in response.body


def test_挑战会让账号和出口一起冷下来(db, account, upstream):
    """账号进长冷却；出口由 `pool/egress_health` 按同一条证据降级。"""
    from chatshare import clock, config
    upstream.status = 200
    upstream.headers = {"cf-mitigated": "challenge"}
    upstream.body = b"<html>challenge</html>"

    run(proxy.fetch_page(db, Gate(db), account_id=account, owner_id="u_1",
                         path="/", exclusive=False))

    card = run(accounts.health_of(db, account))
    assert card.status == "busy"
    assert card.cooldown_until - clock.now() >= config.settings.challenge_cooldown


def test_浏览器要sentinel令牌由服务端代算(db, account, upstream):
    """**这是「发消息毫无反应」的最后一环。**

    官方前端发消息前会 `POST /backend-api/sentinel/chat-requirements` 要令牌，
    再把它放进 `openai-sentinel-chat-requirements-token` 头。它自己调不了上游那个
    接口——那需要 access token，我们刻意不下发给浏览器。

    以前这个前缀在名单里写着 `local` 却没有实现，于是**404**：前端拿不到令牌，
    一条消息都发不出去，而页面看着一切都好。
    """
    import base64 as _b64

    def _jwt(exp):
        payload = _b64.urlsafe_b64encode(json.dumps({
            "exp": exp,
            "https://api.openai.com/auth": {"chatgpt_user_id": "u", "chatgpt_account_id": "acc"},
        }).encode()).decode().rstrip("=")
        return f"header.{payload}.sig"

    upstream.by_path["/api/auth/session"] = (
        200, {"content-type": "application/json"},
        json.dumps({"accessToken": _jwt(9_999_999_999)}).encode())
    upstream.by_path["sentinel/chat-requirements"] = (
        200, {"content-type": "application/json"},
        b'{"token":"sentinel-token","proofofwork":{"required":true,"seed":"s","difficulty":"d"}}')

    response = _forward(db, account, "backend-api/sentinel/chat-requirements",
                        method="POST", body=b'{"p":"whatever"}')

    assert response.status == 200
    payload = json.loads(response.body)
    assert payload["token"] == "sentinel-token"
    assert payload["proofofwork"]["required"] is True, "PoW 交给浏览器自己解"
    # 上游那两枪：换票 + sentinel
    paths = [call["url"] for call in upstream.calls]
    assert any("/api/auth/session" in url for url in paths), "先换票拿 access token"
    assert any("sentinel/chat-requirements" in url for url in paths)


def test_拿不到sentinel令牌就说稍后重试(db, account, upstream):
    """不许把空令牌交给前端：那只会得到一次「请求被拒」，而用户看到的是
    「发消息没反应」。"""
    upstream.status = 500
    upstream.headers = {"content-type": "application/json"}
    upstream.body = b"{}"

    response = _forward(db, account, "backend-api/sentinel/chat-requirements", method="POST")

    assert response.status == 503
