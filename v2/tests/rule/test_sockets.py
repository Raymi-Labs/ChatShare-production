"""WebSocket 中继的规则层测试（方案 3.6）。

每个测试都在问同一件事：**上游的能力有没有可能漏给浏览器，浏览器有没有可能
让我们的服务器去连别的地方。**

四组，对应四条硬要求：

  1. SSRF 闸 —— 伪造的上游地址（换 host、带 user/password、带反斜杠、超长、
     带控制字符）一律拒绝
  2. 不透明引用 —— 浏览器看到的地址里不含上游的能力；引用绑登录态、绑域、随登录态过期
  3. 出网 —— 出口与指纹只从闸口给的租约来，握手带上游凭据
  4. 帧规则 —— 出站白名单、入站身份投影

全程离线：假连接、假 connector、真 SQLite。一条网络都不出。
"""
import asyncio
import inspect
import json
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from starlette.websockets import WebSocket

from chatshare import clock, config
from chatshare.errors import AccountUnavailable, Denied
from chatshare.mirror import identity, sockets
from chatshare.site import routes_ws, session
from chatshare.upstream import client
from chatshare.upstream.gate import Gate

FIXED = 1_790_000_000
DAY = 86400

# 上游观测到的形状：验证令牌与路径都在地址里，所以它一个字节都不能进浏览器。
UPSTREAM = "wss://ws.chatgpt.com/p0/ws/user/private-user?verify=private-verify"

ORIGIN = config.settings.chat_origins["plus"]
HOST = urlsplit(ORIGIN).netloc
OTHER_ORIGIN = config.settings.chat_origins["pro"]


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- 夹具


@pytest.fixture
def live(db, seed):
    """一个登录态 + 一个号。返回 (user_id, sid, account_id)。"""
    def _make(account_id="a_test0000000000000001", user_id="u_socket0000000000001",
              email="socket@example.test", **account):
        seed(account_id, **account)
        with db.write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO users(user_id, email, password_hash, created_at)"
                " VALUES (?,?,?,?)",
                (user_id, email, "x", FIXED))
        sid, _expires = run(session.create(db, user_id))
        with db.write() as conn:
            conn.execute(
                "INSERT INTO account_credentials(account_id, version, kind, secret, created_at)"
                " VALUES (?,?,?,?,?)",
                (account_id, 1, "sess", "sess-secret", FIXED))
        return user_id, sid, account_id
    return _make


@pytest.fixture
def seeded(db, live):
    """在 `live` 之上再放一张生效中的席位，返回 (user_id, sid, account_id)。"""
    def _seat(entitlement_id="e_socket00000000001", **kwargs):
        user_id, sid, account_id = live(**kwargs)
        with db.write() as conn:
            conn.execute(
                "INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at,"
                " ends_at, created_at) VALUES (?,?,'plus',5,?,?,?)",
                (entitlement_id, user_id, FIXED, FIXED + 30 * DAY, FIXED))
            conn.execute(
                "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
                " VALUES (?,?,'active','assign',?)", (entitlement_id, account_id, FIXED))
        return user_id, sid, account_id
    return _seat


def advertise(db, user_id, sid, account_id, *, upstream=UPSTREAM, origin=ORIGIN):
    return run(sockets.advertised_websocket_url(
        db, upstream, sid=sid, owner_id=user_id, account_id=account_id, origin=origin))


def reference_of(url):
    """从浏览器看到的地址里取出引用。顺便断言它确实指在本站。"""
    parsed = urlsplit(url)
    assert (parsed.scheme, parsed.netloc) == ("wss", HOST)
    assert parsed.query == ""
    assert parsed.path.startswith(sockets.RELAY_PATH_PREFIX + "/ref/")
    return parsed.path.rsplit("/", 1)[-1]


# ---------------------------------------------------------------- 1. SSRF 闸


# 伪造的上游地址。每一条都对应闸里的一条检查——它们不是格式洁癖，是
# 「让我们的服务器去连哪里」这件事只能有一个答案。
@pytest.mark.parametrize("url", [
    "wss://attacker.test/p0/ws/user/x?verify=secret",       # 换 host
    "wss://ws.chatgpt.com.attacker.test/x",                 # 后缀伪装
    "wss://ws.chatgpt.com@attacker.test/x",                 # 用户信息里藏主机
    "wss://attacker.test@ws.chatgpt.com/x",                 # 反过来藏
    "wss://user:password@ws.chatgpt.com/x",                 # 带 user/password
    "ws://ws.chatgpt.com/x",                                # 明文
    "wss://ws.chatgpt.com:8443/x",                          # 换端口
    "wss://ws.chatgpt.com/x#fragment",                      # fragment
    "wss://ws.chatgpt.com/\\attacker",                      # 反斜杠：两个解析器读法不同
    "wss://ws.chatgpt.com",                                 # 没有端点
    "https://chatgpt.com/x",                                # 不是 socket
    "wss://ws.chatgpt.com/x\ny",                            # \n 会被 urlsplit 剥掉
    "wss://ws.chatgpt.com/x\ty",                            # \t 同上
    "wss://ws.chatgpt.com/\x00",                            # 控制字符
    "wss://ws.chatgpt.com/" + "a" * 9000,                   # 超长
    "",                                                     # 空
    None,                                                   # 不是字符串
    42,
])
def test_伪造的上游地址一律拒绝(url):
    assert not sockets.trusted_upstream_socket_url(url)


def test_实测到的那个上游形状放行():
    assert sockets.trusted_upstream_socket_url(UPSTREAM)


def test_上游socket源从配置派生而不是写死(monkeypatch):
    monkeypatch.setattr(config, "settings",
                        replace(config.settings, upstream_base="https://ws.example.net"))
    assert sockets._upstream_ws_origin() == "wss://ws.example.net", "不能把 ws. 前缀加两遍"


def test_不可信地址在改写这一步就失败且一行都不写(db, live):
    user_id, sid, account_id = live()
    with pytest.raises(AccountUnavailable):
        advertise(db, user_id, sid, account_id, upstream="wss://attacker.test/x")
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM socket_refs").fetchone()[0] == 0


# ---------------------------------------------------------------- 2. 不透明引用


def test_浏览器看到的地址里没有上游的能力(db, live):
    user_id, sid, account_id = live()
    advertised = advertise(db, user_id, sid, account_id)
    assert advertised.startswith(f"wss://{HOST}{sockets.RELAY_PATH_PREFIX}/ref/")
    for leak in ("private-user", "private-verify", "verify", "p0"):
        assert leak not in advertised


def test_引用与登录态都只以摘要落盘(db, live):
    user_id, sid, account_id = live()
    advertised = advertise(db, user_id, sid, account_id)
    reference = reference_of(advertised)
    with db.read() as conn:
        row = conn.execute("SELECT * FROM socket_refs").fetchone()
    assert row["owner_id"] == user_id and row["account_id"] == account_id
    assert row["origin"] == ORIGIN
    assert row["expires_at"] == FIXED + config.settings.session_days * DAY
    # 真地址在库里（它必须能还原），但引用原文和登录态都不是
    assert row["upstream_url"] == UPSTREAM
    assert reference not in row["ref_digest"] and sid not in row["sid_digest"]
    assert set(row.keys()) == {"ref_digest", "owner_id", "account_id", "sid_digest",
                               "origin", "upstream_url", "created_at", "expires_at"}


def test_引用能还原成上游地址(db, live):
    user_id, sid, account_id = live()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    found = run(sockets.resolve(db, reference, sid=sid, origin=ORIGIN))
    assert found.upstream_url == UPSTREAM
    assert (found.owner_id, found.account_id) == (user_id, account_id)


def test_别人的登录态解不开这个引用(db, live):
    user_id, sid, account_id = live()
    other_id = "u_socket0000000000002"
    with db.write() as conn:
        conn.execute("INSERT INTO users(user_id, email, password_hash, created_at)"
                     " VALUES (?,?,?,?)", (other_id, "other@example.test", "x", FIXED))
    other_sid, _ = run(session.create(db, other_id))
    reference = reference_of(advertise(db, user_id, sid, account_id))
    assert run(sockets.resolve(db, reference, sid=other_sid, origin=ORIGIN)) is None


def test_换个域解不开这个引用(db, live):
    user_id, sid, account_id = live()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    assert run(sockets.resolve(db, reference, sid=sid, origin=OTHER_ORIGIN)) is None


def test_登录态被下线之后引用立刻失效(db, live):
    user_id, sid, account_id = live()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    assert run(session.revoke(db, sid, "user_logout")) == 1
    assert run(sockets.resolve(db, reference, sid=sid, origin=ORIGIN)) is None
    with pytest.raises(Denied):
        advertise(db, user_id, sid, account_id)


def test_引用跟着登录态一起过期(db, live):
    user_id, sid, account_id = live()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    clock.advance(config.settings.session_days * DAY)
    assert run(sockets.resolve(db, reference, sid=sid, origin=ORIGIN)) is None


def test_过期引用在下次签发时被清掉(db, live):
    user_id, sid, account_id = live()
    advertise(db, user_id, sid, account_id)
    # 一个过期的旧引用：登录态换个新的、把旧的那行的有效期推过去，等它过期。
    with db.write() as conn:
        conn.execute("UPDATE socket_refs SET expires_at=?", (FIXED - 1,))
    replace_sid, _ = run(session.create(db, user_id))
    advertise(db, user_id, replace_sid, account_id)
    with db.read() as conn:
        rows = conn.execute("SELECT expires_at FROM socket_refs").fetchall()
    assert len(rows) == 1 and rows[0]["expires_at"] > FIXED


def test_认不出的引用返回空而不是放行(db, live):
    user_id, sid, _account_id = live()
    assert run(sockets.resolve(db, "", sid=sid, origin=ORIGIN)) is None
    assert run(sockets.resolve(db, "guess", sid=sid, origin=ORIGIN)) is None
    assert run(sockets.resolve(db, "guess", sid="", origin=ORIGIN)) is None


# ---------------------------------------------------------------- 3. 响应改写


def test_上游宣告的socket地址被换成本站引用(db, live):
    user_id, sid, account_id = live()
    body = json.dumps({"websocket_url": UPSTREAM, "expires_at": 1}).encode()
    rewritten = run(sockets.rewrite_websocket_urls(
        body, path="backend-api/celsius/ws/user", db=db, sid=sid,
        owner_id=user_id, account_id=account_id, origin=ORIGIN))
    payload = json.loads(rewritten)
    assert payload["expires_at"] == 1
    found = run(sockets.resolve(db, reference_of(payload["websocket_url"]),
                                sid=sid, origin=ORIGIN))
    assert found.upstream_url == UPSTREAM


def test_响应里没有这个字段就一个字节都不动(db, live):
    user_id, sid, account_id = live()
    body = json.dumps({"model": "gpt-5", "websocket_url": None}).encode()
    rewritten = run(sockets.rewrite_websocket_urls(
        body, path="backend-api/celsius/ws/user", db=db, sid=sid,
        owner_id=user_id, account_id=account_id, origin=ORIGIN))
    assert rewritten == json.dumps({"model": "gpt-5", "websocket_url": None}).encode()


def test_研究控制响应里的两个别名都换(db, live):
    user_id, sid, account_id = live()
    body = json.dumps({"_meta": {"websocket_url": UPSTREAM},
                       "meta": {"websocket_url": UPSTREAM}}).encode()
    payload = json.loads(run(sockets.rewrite_websocket_urls(
        body, path="backend-alt/ecosystem/call_mcp", db=db, sid=sid,
        owner_id=user_id, account_id=account_id, origin=ORIGIN)))
    for field in ("_meta", "meta"):
        assert run(sockets.resolve(db, reference_of(payload[field]["websocket_url"]),
                                   sid=sid, origin=ORIGIN)).upstream_url == UPSTREAM


def test_别名里有一个不可信就整体拒绝且不签发(db, live):
    user_id, sid, account_id = live()
    body = json.dumps({"meta": {"websocket_url": UPSTREAM},
                       "_meta": {"websocket_url": "wss://attacker.test/x"}}).encode()
    with pytest.raises(AccountUnavailable):
        run(sockets.rewrite_websocket_urls(
            body, path="backend-api/ecosystem/call_mcp", db=db, sid=sid,
            owner_id=user_id, account_id=account_id, origin=ORIGIN))
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM socket_refs").fetchone()[0] == 0


def message(url=UPSTREAM):
    """父历史里的一条研究工具消息。地址在三个地方出现，只有一个是能力。"""
    return {"id": "m_1", "author": {"role": "tool"},
            "metadata": {"chatgpt_sdk": {"tool_response_metadata": {
                "websocket_url": url, "async_task_conversation_id": "task-1"},
                "widget_state": json.dumps({"quoted_socket": url})}},
            "content": {"parts": ["引用示例：" + url], "websocket_url": url}}


def test_历史里只换那个能力字段其他出现处不动(db, live):
    user_id, sid, account_id = live()
    original = message()
    body = json.dumps({"messages": [original]}).encode()
    payload = json.loads(run(sockets.rewrite_websocket_urls(
        body, path="backend-api/conversations/11111111-1111-4111-8111-111111111111",
        db=db, sid=sid, owner_id=user_id, account_id=account_id, origin=ORIGIN)))
    result = payload["messages"][0]
    assert run(sockets.resolve(db, reference_of(
        result["metadata"]["chatgpt_sdk"]["tool_response_metadata"]["websocket_url"]),
        sid=sid, origin=ORIGIN)).upstream_url == UPSTREAM
    # 正文与 widget 状态里的同一个地址是**数据**，改它会把对话内容改坏。
    assert result["content"]["websocket_url"] == UPSTREAM
    assert json.loads(result["metadata"]["chatgpt_sdk"]["widget_state"])["quoted_socket"] == UPSTREAM
    # 把能力字段填回原值，整条消息必须与原来逐字段相同（只动了那一个字段）。
    result["metadata"]["chatgpt_sdk"]["tool_response_metadata"]["websocket_url"] = UPSTREAM
    assert result == original


@pytest.mark.parametrize("path", [
    "backend-api/me",
    "backend-api/accounts/check",
    "backend-api/conversations",
    "backend-api/conversation",
    "backend-api/celsius/ws/user/extra",
])
def test_没测过的信封一个字节都不动(db, live, path):
    user_id, sid, account_id = live()
    raw = json.dumps({"websocket_url": UPSTREAM, "messages": [message()]}, indent=2).encode()
    assert run(sockets.rewrite_websocket_urls(
        raw, path=path, db=db, sid=sid, owner_id=user_id,
        account_id=account_id, origin=ORIGIN)) == raw


def test_非JSON的响应原样返回(db, live):
    user_id, sid, account_id = live()
    raw = ("引用示例：" + UPSTREAM).encode()
    assert run(sockets.rewrite_websocket_urls(
        raw, path="backend-api/conversations/11111111-1111-4111-8111-111111111111",
        db=db, sid=sid, owner_id=user_id, account_id=account_id, origin=ORIGIN)) == raw


def test_改写用的scheme跟浏览器所在的域走(db, live):
    user_id, sid, account_id = live()
    plain = "http://" + HOST
    assert advertise(db, user_id, sid, account_id, origin=plain).startswith("ws://"), \
        "https 页面上宣告 ws:// 会被浏览器当混合内容同步拒绝"


# ---------------------------------------------------------------- 4. 帧规则


@pytest.mark.parametrize("command", [
    {"type": "connect"},
    {"type": "connect", "presence": {"type": "presence", "state": "foreground"}},
    {"type": "presence", "state": "background"},
    {"type": "subscribe", "topic_id": "conversation-turn-1"},
    {"type": "subscribe", "topic_id": "conversation-turn-1", "offset": "3"},
    {"type": "subscribe", "topic_id": "conversation-turn-1", "offset": 3},
    {"type": "unsubscribe", "topic_id": "conversation-turn-1"},
])
def test_观测到的发布订阅命令放行(command):
    assert sockets.pubsub_batch(json.dumps([{"id": 7, "command": command}])) is not None


def test_空批次放行():
    """什么都不发的批次转发它是无害的（旧实现同样放行）。"""
    assert sockets.pubsub_batch("[]") == []


@pytest.mark.parametrize("command", [
    {}, {"type": "work"}, {"type": "generate"}, {"type": "connect", "messages": []},
    {"type": "connect", "extra": True},
    {"type": "connect", "presence": None},
    {"type": "connect", "presence": {"type": "presence", "state": "invalid"}},
    {"type": "connect", "presence": {"type": "presence", "state": "foreground", "model": "work"}},
    {"type": "subscribe"},
    {"type": "subscribe", "topic_id": ""},
    {"type": "subscribe", "topic_id": "x", "offset": []},
    {"type": "unsubscribe", "topic_id": "x", "offset": "3"},
])
def test_认不出的命令一律拒绝(command):
    assert sockets.pubsub_batch(json.dumps([{"id": 1, "command": command}])) is None


@pytest.mark.parametrize("raw", [
    "不是 JSON", "{}", json.dumps({"id": 1, "command": {"type": "connect"}}),
    json.dumps([{"command": {"type": "connect"}}]),
    json.dumps([{"id": "1", "command": {"type": "connect"}}]),
    json.dumps([{"id": 1, "command": {"type": "connect"}, "extra": 1}]),
    # 重复键：两个解析器读出来的命令不一样，先解成字典会把前面那条悄悄丢掉
    '[{"id":1,"command":{"type":"connect","type":"generate"}}]',
    '[{"id":1,"command":{"type":"connect","state":"x"}}]',
])
def test_认不出的批次一律拒绝(raw):
    assert sockets.pubsub_batch(raw) is None


def test_一批里有一条不认识就整批拒绝():
    valid = {"id": 1, "command": {"type": "connect"}}
    invalid = {"id": 2, "command": {"type": "generate"}}
    assert sockets.pubsub_batch(json.dumps([valid])) is not None
    assert sockets.pubsub_batch(json.dumps([valid, invalid])) is None
    assert sockets.pubsub_batch(json.dumps([invalid, valid])) is None


def test_订阅别人名下的对话被拒绝(db, live):
    user_id, sid, account_id = live()
    other_id = "u_socket0000000000002"
    conv_id = "11111111-1111-4111-8111-111111111111"
    with db.write() as conn:
        conn.execute("INSERT INTO users(user_id, email, password_hash, created_at)"
                     " VALUES (?,?,?,?)", (other_id, "other@example.test", "x", FIXED))
        conn.execute(
            "INSERT INTO conversations(conv_id, owner_id, account_id, title, mode,"
            " created_at, updated_at) VALUES (?,?,?,'','writable',?,?)",
            (conv_id, other_id, account_id, FIXED, FIXED))
    foreign = sockets.pubsub_batch(
        json.dumps([{"id": 1, "command": {"type": "subscribe", "topic_id": conv_id}}]))
    assert not run(sockets.topics_owned(db, foreign, owner_id=user_id))
    # 自己的、和本台账里没有的，都放行——这一条只挡「编号能对上别人的对话」。
    mine = sockets.pubsub_batch(
        json.dumps([{"id": 1, "command": {"type": "subscribe", "topic_id": "conversation-turn-9"}}]))
    assert run(sockets.topics_owned(db, mine, owner_id=user_id))


def test_帧里的身份字段过投影(db, live):
    user_id, _sid, account_id = live()
    frame = json.dumps({"type": "message", "author": {"email": "owner@upstream.test",
                                                      "accessToken": "secret-token"}})
    cleaned = json.loads(sockets.filter_frame(
        frame, mode=sockets.mode_for(exclusive=False),
        identity=identity.synthetic_identity(user_id, account_id)))
    assert cleaned["author"]["email"].endswith("@mirror.invalid")
    assert cleaned["author"]["accessToken"] == ""


def test_独享档不遮身份但凭据照清(db, live):
    user_id, _sid, account_id = live()
    frame = json.dumps({"author": {"email": "owner@upstream.test", "accessToken": "secret"}})
    cleaned = json.loads(sockets.filter_frame(
        frame, mode=sockets.mode_for(exclusive=True),
        identity=identity.synthetic_identity(user_id, account_id)))
    assert cleaned["author"]["email"] == "owner@upstream.test"
    assert cleaned["author"]["accessToken"] == ""


@pytest.mark.parametrize("frame", ["", "ping", "[DONE]", "not json at all"])
def test_不是JSON的帧原样放行(frame):
    """心跳、ACK 这一类不是 JSON，改了只会改坏。"""
    assert sockets.filter_frame(
        frame, mode="scrub",
        identity=identity.synthetic_identity("u_x", "a_x")) == frame


# ---------------------------------------------------------------- 中继（离线）


class FakeLink:
    """一条假连接。入站靠 `feed`，出站记在 `sent` 里。

    `close` 必须可以重复调用——这是 `sockets.Link` 的约定（两个泵会各自收尾），
    假连接也得照这个约定来，否则测出来的行为不是真的。
    """

    def __init__(self):
        self._queue = asyncio.Queue()
        self.sent = []
        self.closed = []
        self._closed = False

    def feed(self, item):
        self._queue.put_nowait(item)

    def finish(self):
        self._queue.put_nowait(None)

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        return await self._queue.get()

    async def close(self, code=1000, reason=""):
        if self._closed:
            return
        self._closed = True
        self.closed.append((code, reason))


def make_guard(authorize=None, topics_owned=None):
    async def ok():
        return None

    async def owned(_batch):
        return True

    return sockets.Guard(authorize=authorize or ok, topics_owned=topics_owned or owned)


CONNECT = json.dumps([{"id": 1, "command": {"type": "connect"}}])


def test_出站只把白名单内的命令转给上游(db, live):
    user_id, _sid, account_id = live()
    upstream, browser = FakeLink(), FakeLink()
    browser.feed(CONNECT)
    browser.finish()
    run(sockets.relay(upstream, browser, mode="scrub",
                      identity=identity.synthetic_identity(user_id, account_id),
                      guard=make_guard()))
    assert upstream.sent == [CONNECT]
    assert browser.closed == [(1000, "")]


def test_未知命令以1008关掉浏览器且不转发(db, live):
    user_id, _sid, account_id = live()
    upstream, browser = FakeLink(), FakeLink()
    browser.feed(json.dumps([{"id": 1, "command": {"type": "generate"}}]))
    run(sockets.relay(upstream, browser, mode="scrub",
                      identity=identity.synthetic_identity(user_id, account_id),
                      guard=make_guard()))
    assert upstream.sent == []
    assert browser.closed == [(1008, "Unsupported socket command")]


def test_二进制帧以1008关掉浏览器(db, live):
    user_id, _sid, account_id = live()
    upstream, browser = FakeLink(), FakeLink()
    browser.feed(b"\x00\x01")
    run(sockets.relay(upstream, browser, mode="scrub",
                      identity=identity.synthetic_identity(user_id, account_id),
                      guard=make_guard()))
    assert upstream.sent == []
    assert browser.closed == [(1008, "Unsupported socket command")]


def test_别人名下的对话订阅以1008关掉(db, live):
    user_id, _sid, account_id = live()
    upstream, browser = FakeLink(), FakeLink()
    browser.feed(json.dumps([{"id": 1, "command": {"type": "subscribe",
                                                   "topic_id": "11111111-1111-4111-8111-111111111111"}}]))

    async def owns_nothing(_batch):
        return False

    run(sockets.relay(upstream, browser, mode="scrub",
                      identity=identity.synthetic_identity(user_id, account_id),
                      guard=make_guard(topics_owned=owns_nothing)))
    assert upstream.sent == []
    assert browser.closed == [(1008, "Conversation not available")]


def test_上游的帧过了投影才下发(db, live):
    user_id, _sid, account_id = live()
    upstream, browser = FakeLink(), FakeLink()
    upstream.feed(json.dumps({"author": {"email": "owner@upstream.test"}}))
    upstream.finish()
    run(sockets.relay(upstream, browser, mode="scrub",
                      identity=identity.synthetic_identity(user_id, account_id),
                      guard=make_guard()))
    assert json.loads(browser.sent[0])["author"]["email"].endswith("@mirror.invalid")


def test_上游发来二进制帧就结束中继(db, live):
    user_id, _sid, account_id = live()
    upstream, browser = FakeLink(), FakeLink()
    upstream.feed(b"\x00\x01")
    run(sockets.relay(upstream, browser, mode="scrub",
                      identity=identity.synthetic_identity(user_id, account_id),
                      guard=make_guard()))
    assert browser.sent == []
    assert browser.closed == [(1011, "Unexpected binary frame from upstream")]


def test_席位作废之后连接被关掉(db, live):
    user_id, _sid, account_id = live()
    upstream, browser = FakeLink(), FakeLink()

    async def gone():
        raise Denied("席位已经换到别的号上。")

    upstream.feed("{}")
    run(sockets.relay(upstream, browser, mode="scrub",
                      identity=identity.synthetic_identity(user_id, account_id),
                      guard=make_guard(authorize=gone)))
    assert browser.sent == []
    assert browser.closed == [(1008, "Chat session no longer available")]


def test_复查遇到的库错误不被吞掉(db, live):
    user_id, _sid, account_id = live()
    upstream, browser = FakeLink(), FakeLink()

    async def broken():
        raise RuntimeError("库出错了")

    upstream.feed("{}")
    with pytest.raises(RuntimeError):
        run(sockets.relay(upstream, browser, mode="scrub",
                          identity=identity.synthetic_identity(user_id, account_id),
                          guard=make_guard(authorize=broken)))


# ---------------------------------------------------------------- 路由与出网


class FakeConnector:
    """假的上游连接口。

    它**记下 lease 与握手头**，因为这里要验的正是「出口与指纹只能从 lease 来、
    握手要带上游凭据」这两件事——调换任何一个都必须是可见的。

    `after` 在握手那一刻执行，用来制造「连上之后世界变了」这种情况。
    """

    def __init__(self, handshake=None, error=None, after=None):
        self.handshake = handshake
        self.error = error
        self.after = after
        self.calls = []

    async def connect(self, lease, url, *, headers):
        self.calls.append(SimpleNamespace(lease=lease, url=url, headers=dict(headers)))
        if self.after is not None:
            result = self.after()
            if inspect.isawaitable(result):
                await result
        if self.error is not None:
            raise self.error
        return self.handshake or sockets.Handshake(101, {}, FakeLink())


class FakeSocket:
    """把 Starlette 的 WebSocket 需要的那些东西装出来，走真实的 `WebSocket`。

    走真的那一个（而不是自己写一个鸭子类）是为了让 `accept` / `close` /
    `receive` 的状态机也参与进来——适配层最容易错的就是它们。
    """

    def __init__(self, db, connector, *, cookies="", query="", host=HOST,
                 messages=({"type": "websocket.connect"},), gate=None):
        self.sent = []
        self._queue = asyncio.Queue()
        for message in messages:
            self._queue.put_nowait(message)
        self.app = SimpleNamespace(state=SimpleNamespace(
            db=db, gate=gate or Gate(db), ws_connector=connector))
        headers = [(b"host", host.encode())]
        if cookies:
            headers.append((b"cookie", cookies.encode()))
        scope = {"type": "websocket", "path": "/", "scheme": "wss",
                 "query_string": query.encode(), "headers": headers,
                 "app": self.app, "subprotocols": []}
        self.websocket = WebSocket(scope, self._receive, self._send)

    async def _receive(self):
        return await self._queue.get()

    async def _send(self, message):
        self.sent.append(message)

    @property
    def closes(self):
        return [m for m in self.sent if m["type"] == "websocket.close"]

    @property
    def accepted(self):
        return any(m["type"] == "websocket.accept" for m in self.sent)


def cookie_header(sid):
    return f"{session.COOKIE_NAME}={sid}"


def move_seat(db, from_account_id, to_account_id, *, entitlement_id="e_socket00000000001",
              egress_id="g_test0000000000001"):
    """把席位从一个号换到另一个号。换号是追加一行、旧行标 released（方案 2.4）。

    新号复用夹具那个出口：`egress.url` 是唯一的，另造一行会被忽略掉。
    """
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO accounts(account_id, plan_type, status, egress_id,"
            " fingerprint, created_at) VALUES (?, 'plus', 'normal', ?,"
            " '{\"impersonate\":\"safari15_3\"}', ?)", (to_account_id, egress_id, FIXED))
        conn.execute("INSERT OR REPLACE INTO state_cards(account_id, status, reason,"
                     " cooldown_until, since, downgrade_at, updated_at)"
                     " VALUES (?,'normal','',0,?,0,?)", (to_account_id, FIXED, FIXED))
        conn.execute("UPDATE seats SET state='released' WHERE account_id=?", (from_account_id,))
        conn.execute(
            "INSERT INTO seats(entitlement_id, account_id, state, reason, assigned_at)"
            " VALUES (?,?,'active','swap',?)", (entitlement_id, to_account_id, FIXED))


def test_没有引用就直接关掉且不接受连接(db, seeded):
    user_id, sid, _account_id = seeded()
    connector = FakeConnector()
    fake = FakeSocket(db, connector, cookies=cookie_header(sid))
    run(routes_ws.relay_user_socket(fake.websocket, "guess"))
    assert fake.closes == [{"type": "websocket.close", "code": 1008, "reason": ""}]
    assert not fake.accepted and connector.calls == []


def test_没登录就直接关掉(db, seeded):
    _user_id, _sid, _account_id = seeded()
    connector = FakeConnector()
    fake = FakeSocket(db, connector)
    run(routes_ws.relay_user_socket(fake.websocket, "guess"))
    assert [m["code"] for m in fake.closes] == [1008]
    assert not fake.accepted and connector.calls == []


def test_没有上游连接口就明确失败(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    fake = FakeSocket(db, None, cookies=cookie_header(sid))
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert [m["code"] for m in fake.closes] == [1011]
    assert not fake.accepted


def test_地址里带查询串一律关掉(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    fake = FakeSocket(db, FakeConnector(), cookies=cookie_header(sid), query="x=1")
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert [m["code"] for m in fake.closes] == [1008]


def test_来错了域一律关掉(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    fake = FakeSocket(db, FakeConnector(), cookies=cookie_header(sid), host="evil.test")
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert [m["code"] for m in fake.closes] == [1008]


def test_席位换号之后旧引用作废(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    move_seat(db, account_id, "a_test0000000000000002")
    connector = FakeConnector()
    fake = FakeSocket(db, connector, cookies=cookie_header(sid))
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert [m["code"] for m in fake.closes] == [1008]
    assert connector.calls == []


def test_出网走闸口给的租约并带上游凭据(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    upstream = FakeLink()
    upstream.feed(json.dumps({"author": {"email": "owner@upstream.test"}}))
    upstream.finish()
    connector = FakeConnector(handshake=sockets.Handshake(101, {}, upstream))
    fake = FakeSocket(db, connector, cookies=cookie_header(sid),
                      messages=({"type": "websocket.connect"},))
    run(routes_ws.relay_user_socket(fake.websocket, reference))

    assert len(connector.calls) == 1
    call = connector.calls[0]
    assert call.url == UPSTREAM
    assert call.lease.account_id == account_id
    assert call.lease.egress_url == "http://127.0.0.1:1080", "出口只能来自租约"
    assert call.lease.fingerprint == {"user-agent": "test"}, "指纹只能来自租约"
    assert call.headers["Origin"] == "https://chatgpt.com"
    # 库里的凭据是存储形态 `sess-<真实 cookie>`（夹具第 67 行就是这么写的），
    # 发出去必须是剥掉前缀的 cookie 真实值。这条断言以前写的是 `...=sess-secret`，
    # 等于把 bug 当成规格钉住了：上游收到带前缀的 cookie 只会当成没登录，
    # 回一个 200 的登出正文（2026-09-30 全池误判的根因就在这里）。
    assert call.headers["cookie"] == "__Secure-next-auth.session-token=secret"
    # 上游那一帧过了投影才到浏览器
    frames = [m["text"] for m in fake.sent if m["type"] == "websocket.send"]
    assert json.loads(frames[0])["author"]["email"].endswith("@mirror.invalid")
    # 正常结束之后两端都收尾了
    assert upstream.closed == [(1000, "")]


def test_浏览器发来的命令原样转给上游(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    upstream = FakeLink()
    connector = FakeConnector(handshake=sockets.Handshake(101, {}, upstream))
    fake = FakeSocket(db, connector, cookies=cookie_header(sid), messages=(
        {"type": "websocket.connect"},
        {"type": "websocket.receive", "text": CONNECT},
        {"type": "websocket.disconnect", "code": 1000},
    ))
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert upstream.sent == [CONNECT]


def test_号在冷却时不出网(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    with db.write() as conn:
        conn.execute("UPDATE state_cards SET cooldown_until=? WHERE account_id=?",
                     (FIXED + 600, account_id))
    connector = FakeConnector()
    fake = FakeSocket(db, connector, cookies=cookie_header(sid))
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert [m["code"] for m in fake.closes] == [1011]
    assert connector.calls == []
    assert not fake.accepted


def test_上游连不上时按网络异常记账(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    connector = FakeConnector(error=client.UpstreamNetworkError("连不上"))
    fake = FakeSocket(db, connector, cookies=cookie_header(sid))
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert [m["code"] for m in fake.closes] == [1011]
    with db.read() as conn:
        events = conn.execute("SELECT kind, verdict FROM health_events").fetchall()
    assert [(e["kind"], e["verdict"]) for e in events] == [("history", "network_error")]


def test_上游拒绝握手时按状态码记账(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    connector = FakeConnector(handshake=sockets.Handshake(429, {"retry-after": "60"}))
    fake = FakeSocket(db, connector, cookies=cookie_header(sid))
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert [m["code"] for m in fake.closes] == [1011]
    assert not fake.accepted
    with db.read() as conn:
        event = conn.execute("SELECT verdict FROM health_events").fetchone()
        card = conn.execute("SELECT status, cooldown_until FROM state_cards"
                            " WHERE account_id=?", (account_id,)).fetchone()
    assert event["verdict"] == "rate_limited"
    assert card["status"] == "busy"
    assert card["cooldown_until"] == FIXED + max(60, config.settings.cooldown_429)


def test_号没有上游凭据时不出网且如实记成鉴权失败(db, seeded):
    """凭据从租约里取（闸口放行时读好的），缺了就当场失败——不许拿空串去敲门。"""
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    with db.write() as conn:
        conn.execute("UPDATE account_credentials SET retired_at=? WHERE account_id=?",
                     (FIXED, account_id))
    connector = FakeConnector()
    fake = FakeSocket(db, connector, cookies=cookie_header(sid))
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert [m["code"] for m in fake.closes] == [1011]
    assert connector.calls == [] and not fake.accepted
    with db.read() as conn:
        event = conn.execute("SELECT verdict FROM health_events").fetchone()
        card = conn.execute("SELECT status FROM state_cards WHERE account_id=?",
                            (account_id,)).fetchone()
    assert event["verdict"] == "auth_failed"
    assert card["status"] == "busy"


def test_握手成功后租约立刻结算而不是握着(db, seeded):
    """一条长连接不能把这个号按小时占住：闸口的账按「一次出网请求」记。"""
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    upstream = FakeLink()
    connector = FakeConnector(handshake=sockets.Handshake(101, {}, upstream))
    fake = FakeSocket(db, connector, cookies=cookie_header(sid), messages=(
        {"type": "websocket.connect"},
        {"type": "websocket.disconnect", "code": 1000},
    ))
    gate = Gate(db)
    fake.app.state.gate = gate
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert gate.counters.account_inflight(account_id) == 0
    with db.read() as conn:
        event = conn.execute("SELECT kind, verdict FROM health_events").fetchone()
    assert (event["kind"], event["verdict"]) == ("history", "ok")


def test_中继中途席位被换走就关掉连接(db, seeded):
    """握手时合法不等于一直合法：复查发现换号必须立刻断，那一帧不许再下发。"""
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    upstream = FakeLink()
    connector = FakeConnector(handshake=sockets.Handshake(101, {}, upstream),
                              after=lambda: move_seat(db, account_id, "a_test0000000000000002"))
    fake = FakeSocket(db, connector, cookies=cookie_header(sid))
    upstream.feed(json.dumps({"author": {"email": "owner@upstream.test"}}))
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert fake.accepted, "换号发生在握手之后，所以这次连接确实建立过"
    assert [m for m in fake.sent if m["type"] == "websocket.send"] == []
    assert fake.closes == [{"type": "websocket.close", "code": 1008,
                            "reason": "Chat session no longer available"}]


def test_中继中途登录态被下线就关掉连接(db, seeded):
    user_id, sid, account_id = seeded()
    reference = reference_of(advertise(db, user_id, sid, account_id))
    upstream = FakeLink()

    def logout():
        return session.revoke(db, sid, "user_logout")

    connector = FakeConnector(handshake=sockets.Handshake(101, {}, upstream), after=logout)
    fake = FakeSocket(db, connector, cookies=cookie_header(sid))
    upstream.feed(json.dumps({"author": {"email": "owner@upstream.test"}}))
    run(routes_ws.relay_user_socket(fake.websocket, reference))
    assert [m for m in fake.sent if m["type"] == "websocket.send"] == []
    assert [m["code"] for m in fake.closes] == [1008]


def test_路由只挂在中继路径上(db, seeded):
    """WebSocket 路由按协议类型匹配，HTTP 通配路由挡不住它——但它也不许挂到别处。"""
    paths = [route.path for route in routes_ws.router.routes]
    assert paths == [f"{sockets.RELAY_PATH_PREFIX}/{sockets.REF_SEGMENT}/{{reference}}"]
    for route in routes_ws.router.routes:
        assert type(route).__name__ == "APIWebSocketRoute"


def test_改写模块自己不注册任何路由():
    """它靠模块导入被引用；一个 HTTP 路由落在这里会和贪婪通配路由赛跑。"""
    assert not hasattr(sockets, "router")
    assert not hasattr(sockets, "app")
