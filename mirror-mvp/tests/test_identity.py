"""一个号对外只有一台固定机器；乘客只贡献 prompt。

2026-10-17 实测：同一会话第二条消息被上游回 `403 Unusual activity ... from
your device`，绕过我们的边缘直连镜像也一样。原因不是一个请求写错了，而是
同一条请求里同时存在两个客户端：账号 jar 的 `oai-did`（会话在哪台机器上创建）
与乘客的 `oai-device-id`、账号的 TLS/UA 与乘客的屏幕/时区。

口径见 `docs/V3-IDENTITY.md`：一个号 = 一台固定机器；时区跟出口 IP，界面语言
zh-CN；头、发送体、页面垫片三层一致；没有档案的号保持旧行为。
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest_asyncio

from mirror import identity
from mirror.accounts import Account, StaticAccounts
from mirror.app import create_app
from mirror.config import Settings
from mirror.identity import Client
from mirror.pool import Pool
from tests.conftest import ACCOUNT, _serve, as_seat
from tests.fake_upstream import OUR_COOKIE, FakeUpstream

KEY = "test-key"
FIREFOX_UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:156.0) "
              "Gecko/20100101 Firefox/156.0")
CHROME_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
             "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36")


def _client(**over) -> Client:
    base = dict(user_agent=FIREFOX_UA, platform="Linux", locale="zh-CN",
                timezone="Asia/Tokyo", screen_width=1366, screen_height=768,
                viewport_width=1366, viewport_height=657, pixel_ratio=1.0,
                dark_mode=False, app_name="chatgpt.com",
                device_id="device-from-vm", hardware_concurrency=2)
    base.update(over)
    return Client(**base)


def _gate(client: Client | None, fingerprint: str = "firefox147",
          user_agent: str = FIREFOX_UA,
          cookies: dict | None = None):
    from mirror.upstream import Gate
    settings = Settings(
        upstream_origin="https://chatgpt.com", proxy=None,
        cookies=cookies if cookies is not None else {"oai-did": "jar-device"},
        user_agent=user_agent, originator="chatgpt.com",
        fingerprint=fingerprint, client=client, locale="zh-CN,zh;q=0.9")
    return Gate(settings)


def _inbound() -> dict[str, str]:
    return {
        "User-Agent": CHROME_UA,
        "sec-ch-ua": '"Chromium";v="155", "Not;A=Brand";v="24"',
        "sec-ch-ua-platform": '"macOS"',
        "oai-device-id": "passenger-device",
        "oai-session-id": "passenger-session",
        "oai-language": "en-US",
        "oai-telemetry": "[0,null]",
        "oai-echo-logs": "0,1",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br, zstd",
        "openai-sentinel-chat-requirements-token": "keep-sentinel",
        "x-conduit-token": "keep-conduit",
    }


# ---------------------------------------------------------------- 头


def test_firefox号_乘客身份一个都不出去():
    headers = _gate(_client()).outbound_headers(_inbound(), "POST",
                                                "https://chatgpt.com")
    lowered = {k.lower(): v for k, v in headers.items()}
    assert lowered["user-agent"] == FIREFOX_UA
    assert lowered["oai-language"] == "zh-CN"
    assert lowered["oai-device-id"] == "device-from-vm"
    assert lowered["accept-language"].startswith("zh-CN")
    for gone in ("oai-session-id", "oai-telemetry", "oai-echo-logs",
                 "sec-ch-ua", "sec-ch-ua-platform"):
        assert gone not in lowered, f"{gone} 仍然来自乘客"


def test_chrome号_client_hints也换成同一个版本():
    client = _client(user_agent=CHROME_UA, platform="macOS", device_id="d1")
    headers = _gate(client, fingerprint="chrome155", user_agent=CHROME_UA) \
        .outbound_headers(_inbound(), "POST", "https://chatgpt.com")
    lowered = {k.lower(): v for k, v in headers.items()}
    assert lowered["user-agent"] == CHROME_UA
    assert 'Chrome";v="155"' in lowered["sec-ch-ua"]
    assert lowered["sec-ch-ua-platform"] == '"macOS"'
    assert lowered["oai-language"] == "zh-CN"


def test_握手头原样保留():
    headers = _gate(_client()).outbound_headers(_inbound(), "POST",
                                                "https://chatgpt.com")
    lowered = {k.lower(): v for k, v in headers.items()}
    assert lowered["openai-sentinel-chat-requirements-token"] == "keep-sentinel"
    assert lowered["x-conduit-token"] == "keep-conduit"
    assert lowered["accept-encoding"] == "gzip, deflate, br, zstd"


def test_设备号同时写进_cookie():
    gate = _gate(_client(device_id="profile-device"),
                 cookies={"oai-did": "old-device", "other": "x"})
    assert "oai-did=profile-device" in gate.cookies()
    assert "old-device" not in gate.cookies()


def test_小写的_user_agent_不会留下第二份():
    inbound = {"user-agent": CHROME_UA, "sec-ch-ua": "x"}
    headers = _gate(_client()).outbound_headers(inbound, "GET",
                                                "https://chatgpt.com")
    assert [name.lower() for name in headers].count("user-agent") == 1


def test_没有档案的号保持旧行为():
    """滚动发布兼容：没有 client 的号不能被这批改动改样子。"""
    headers = _gate(None, fingerprint="", user_agent="template-UA") \
        .outbound_headers(_inbound(), "POST", "https://chatgpt.com")
    lowered = {k.lower(): v for k, v in headers.items()}
    assert lowered["user-agent"] == CHROME_UA
    assert lowered["oai-device-id"] == "passenger-device"


# ---------------------------------------------------------------- 发送体


SEND = {
    "action": "next",
    "messages": [{"id": "m1", "author": {"role": "user"},
                  "content": {"content_type": "text", "parts": ["你好"]}}],
    "conversation_id": "conv-1",
    "parent_message_id": "p-1",
    "timezone": "Asia/Shanghai",
    "timezone_offset_min": -480,
    "client_contextual_info": {"screen_width": 2560, "screen_height": 1440,
                               "page_width": 1000, "page_height": 700,
                               "pixel_ratio": 2, "is_dark_mode": True,
                               "app_name": "chat.chatshare.tv",
                               "time_since_loaded": 11},
}


def test_发送体只换身份字段_prompt_和会话_id_不动():
    out = json.loads(identity.normalize_send_body(
        json.dumps(SEND).encode(), _client()))
    assert out["timezone"] == "Asia/Tokyo"
    assert out["timezone_offset_min"] == -540, "东京是 UTC+9（JS 的符号是负的）"
    ctx = out["client_contextual_info"]
    assert (ctx["screen_width"], ctx["screen_height"]) == (1366, 768)
    assert (ctx["page_width"], ctx["page_height"]) == (1366, 657)
    assert ctx["app_name"] == "chatgpt.com"
    assert ctx["time_since_loaded"] == 11, "不是身份字段，别动"
    assert out["messages"] == SEND["messages"]
    assert out["conversation_id"] == "conv-1"
    assert out["parent_message_id"] == "p-1"


def test_发不出去的体原样返回():
    for raw in (b"not json", b"[]", b"", b"{}"):
        assert identity.normalize_send_body(raw, _client()) == raw


def test_客户端元数据解析_坏值退回缺省():
    client = Client.from_payload({"locale": "zh-CN", "timezone": "Asia/Tokyo",
                                  "screen_width": "oops", "dark_mode": 1,
                                  "device_id": "d"})
    assert client.timezone == "Asia/Tokyo"
    assert client.screen_width is None
    assert client.dark_mode is True
    assert Client.from_payload("nonsense") is None


def test_凭据里的_UA_填进没有_UA_的客户端():
    client = identity.with_account_agent(Client(), "Account-UA")
    assert client.user_agent == "Account-UA"


# ---------------------------------------------------------------- 页面垫片


def test_垫片标签在最前面且带档案值():
    client = _client()
    snippet = identity.tags(client)
    assert identity.SHIM_PATH in snippet
    assert "data-cs-identity=" in snippet
    document = "<html><head><title>x</title></head><body></body></html>"
    injected = identity.inject(document, snippet)
    assert injected.startswith("<html><head>" + snippet)
    assert "device-from-vm" in injected
    assert identity.tags(None) == ""


# ---------------------------------------------------------------- 端到端


def _account() -> Account:
    return Account(
        account_id=ACCOUNT, plan="plus",
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE,
                 "oai-did": "jar-device"},
        user_agent=FIREFOX_UA, originator="chatgpt.com", access_token="",
        seats=3, fingerprint="firefox147", client=_client())


@pytest_asyncio.fixture
async def wired(tmp_path):
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin, proxy=None, cookies={},
        user_agent="template-UA", originator="chatgpt.com",
        access_token="", plan_type="plus", sandbox_origin=upstream.origin,
        state_dir=str(tmp_path), carpool_origin="http://carpool.invalid",
        carpool_key=KEY)
    pool = Pool(settings, StaticAccounts([_account()]))
    pool._sync = None  # Static transport fixture: no business authority.
    app = create_app(pool)
    app.state.event_reporter.settings = replace(settings, carpool_origin='')
    async with _serve(app) as (base, port):
        yield base, pool, upstream
    await pool.aclose()
    await upstream.stop()


async def test_端到端_上游看到的只有这个号(wired):
    from curl_cffi.requests import AsyncSession
    base, _, upstream = wired
    request_headers = {**as_seat("seat-1", secret=KEY),
                       "oai-device-id": "passenger-device",
                       "oai-session-id": "passenger-session",
                       "sec-ch-ua": '"Chromium";v="155"'}
    async with AsyncSession() as client:
        page = await client.get(f"{base}/", headers=request_headers)
        assert page.status_code == 200
        assert identity.SHIM_PATH in page.text
        seen = [row for row in upstream.seen if row.target == "/"][-1]
        assert seen.headers["user-agent"] == FIREFOX_UA
        assert seen.headers.get("oai-device-id") == "device-from-vm"
        assert "oai-session-id" not in seen.headers


async def test_两个号各自拿到自己的垫片_不串号(wired, tmp_path):
    """文档带的是号自己的档案。**缓存是这份档案最容易串出去的地方**：
    今天文档不进响应缓存（只有 widget 与会话列表进，且键里带了身份），
    这条测试把这件事钉住——将来谁给文档加缓存，这里先红。"""
    from curl_cffi.requests import AsyncSession
    base, pool, upstream = wired
    second = replace(_account(), account_id="acc-second",
                     client=_client(device_id="device-of-second",
                                    timezone="Europe/Berlin"))
    pool.accounts = StaticAccounts([_account(), second])

    async with AsyncSession() as client:
        first = await client.get(f"{base}/", headers=as_seat("seat-1", secret=KEY))
        other = await client.get(f"{base}/", headers=as_seat(
            "seat-1", secret=KEY, account="acc-second"))
    assert "device-from-vm" in first.text
    assert "device-of-second" not in first.text
    assert "device-of-second" in other.text
    assert "device-from-vm" not in other.text


def test_平台字段按两种语义分别映射():
    """navigator.platform 是 MacIntel/Win32/Linux x86_64；
    UA-CH / Sec-CH-UA-Platform 是 macOS/Windows/Linux。不能互相填。"""
    assert identity.nav_platform("Linux x86_64") == "Linux x86_64"
    assert identity.nav_platform("Linux") == "Linux x86_64"
    assert identity.nav_platform("macOS") == "MacIntel"
    assert identity.nav_platform("MacIntel") == "MacIntel"
    assert identity.nav_platform("Windows") == "Win32"
    assert identity.nav_platform("") == ""

    assert identity.ua_platform("Linux x86_64") == "Linux"
    assert identity.ua_platform("MacIntel") == "macOS"
    assert identity.ua_platform("Win32") == "Windows"
    assert identity.ua_platform("") == ""


def test_垫片里两种平台都给了正确的值():
    payload = identity.shim_payload(_client(platform="Linux x86_64"))
    assert payload["platform"] == "Linux x86_64"
    assert payload["ua_platform"] == "Linux"


def test_前导空白的发送体也会被归一化():
    """首字节不是 `{` 不代表不是 JSON；以前会整条跳过。"""
    body = b"  \n" + json.dumps(SEND).encode()
    out = json.loads(identity.normalize_send_body(body, _client()))
    assert out["timezone"] == "Asia/Tokyo"
    assert out["client_contextual_info"]["screen_width"] == 1366


async def test_发送体里的_prompt_不被沙箱域名映射改写(wired):
    """乘客的话里恰好出现沙箱地址时，prompt 也必须一个字节不变。"""
    from curl_cffi.requests import AsyncSession
    base, _, upstream = wired
    text = f"{base}/sandbox/some/path 请总结"
    body = json.dumps({**SEND, "conversation_id": None, "messages": [
        {"id": "m1", "author": {"role": "user"},
         "content": {"content_type": "text", "parts": [text]}}]}).encode()
    async with AsyncSession() as client:
        answer = await client.post(f"{base}/backend-api/f/conversation",
                                   data=body, headers=as_seat("seat-1", secret=KEY))
        assert answer.status_code == 200
    sent = json.loads([row for row in upstream.seen
                       if row.target == "/backend-api/f/conversation"][-1].body)
    assert sent["messages"][0]["content"]["parts"] == [text]


async def test_端到端_发送体里的时区也换了(wired):
    from curl_cffi.requests import AsyncSession
    base, _, upstream = wired
    # 第一发的新会话 id 是 null（实测：客户端自己造本地 id，不向服务端要）。
    # 非空 id 会走席位归属校验，这里测的是身份归一化，不是隔离。
    body = json.dumps({**SEND, "conversation_id": None}).encode()
    async with AsyncSession() as client:
        answer = await client.post(f"{base}/backend-api/f/conversation",
                                   data=body, headers=as_seat("seat-1", secret=KEY))
        assert answer.status_code == 200
    seen = [row for row in upstream.seen
            if row.target == "/backend-api/f/conversation"][-1]
    sent = json.loads(seen.body)
    assert sent["timezone"] == "Asia/Tokyo"
    assert sent["client_contextual_info"]["screen_width"] == 1366
    assert sent["messages"] == SEND["messages"]
