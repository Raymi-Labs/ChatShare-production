"""放行名单与身份投影的规则层测试。

这两块是 2026-09-30 那次泄漏（`/codex` 返回上游账号可用凭据）的直接修复，
所以测试按「泄漏会怎么复发」来写，而不是按代码分支来写。
"""
import json

import pytest

from chatshare.mirror.allowlist import decide_api, decide_page
from chatshare.mirror.identity import (
    project,
    scrub_bootstrap_html,
    scrub_value,
)

SHARED = {"exclusive": False}
SOLO = {"exclusive": True}

IDENTITY = {
    "id": "user-abc",
    "account_id": "workspace-abc",
    "email": "abc@mirror.invalid",
    "name": "ChatGPT",
}


# ---------------------------------------------------------------- 页面放行

def test_codex页面被拒():
    """这条路径就是 2026-09-30 确认泄漏的那条。"""
    assert decide_page("/codex", **SHARED).kind == "deny"
    assert decide_page("/codex", **SOLO).kind == "deny"


def test_没列过的页面一律拒绝():
    """默认拒绝。官方今天加一个页面，明天不会自动变成我们的漏洞。"""
    for path in ("/some/new/thing", "/labs", "/admin", "/v2/whatever"):
        assert decide_page(path, **SHARED).kind == "deny", path
        assert decide_page(path, **SOLO).kind == "deny", path


def test_主聊天页与对话页放行():
    assert decide_page("/", **SHARED).kind == "page"
    assert decide_page("", **SHARED).kind == "page"
    conv = "/c/68e1a2b3-4c5d-6e7f-8a9b-0c1d2e3f4a5b"
    assert decide_page(conv, **SHARED).kind == "page"
    assert decide_page(conv, **SOLO).kind == "page"


def test_对话页的data变体同样放行():
    conv = "/c/68e1a2b3-4c5d-6e7f-8a9b-0c1d2e3f4a5b.data"
    assert decide_page(conv, **SHARED).kind == "page"


def test_设置页只有独享开放():
    for path in ("/settings", "/settings.data", "/profile", "/personalization"):
        assert decide_page(path, **SHARED).kind == "deny", path
        assert decide_page(path, **SOLO).kind == "page", path


def test_要钱的页面两种档位都不开():
    for path in ("/pricing", "/upgrade", "/auth/login", "/logout"):
        assert decide_page(path, **SHARED).kind == "deny", path
        assert decide_page(path, **SOLO).kind == "deny", path


# ---------------------------------------------------------------- 接口放行

def _forwarded(path: str, *, exclusive: bool) -> bool:
    action, _ = decide_api(path, exclusive=exclusive)
    return action == "forward"


def test_没列过的接口一律拒绝():
    assert decide_api("backend-api/unknown/thing", **SHARED)[0] == "deny"
    assert decide_api("backend-api/unknown/thing", **SOLO)[0] == "deny"


def test_付费面接口不转发():
    """价格、账单、升级提示都来自上游——放出去等于给用户看别人的账单。"""
    for path in (
        "backend-api/payments/checkout",
        "backend-api/checkout_pricing_config",
        "backend-api/pageConfigs/billing",
        "backend-api/amphora/notifications",
        "backend-api/tpp/default-tab-recommendation",
    ):
        assert not _forwarded(path, exclusive=False), path
        assert not _forwarded(path, exclusive=True), path


def test_历史列表本地应答():
    action, _ = decide_api("backend-api/conversations", **SHARED)
    assert action == "local"


def test_鉴权接口不下发上游令牌():
    action, _ = decide_api("api/auth/session", **SHARED)
    assert action == "local"
    assert decide_api("api/auth/refresh", **SHARED)[0] == "deny"


def test_账号管理接口拒绝():
    for path in ("backend-api/accounts/delete", "backend-api/accounts/settings"):
        assert decide_api(path, **SHARED)[0] == "deny", path
        assert decide_api(path, **SOLO)[0] == "deny", path


def test_个人空间接口按档位区别():
    for path in ("backend-api/gizmos", "backend-api/projects", "backend-api/library"):
        assert decide_api(path, **SHARED)[0] == "block_shared", path
        assert _forwarded(path, exclusive=True), path


def test_backend_alt归一到backend_api():
    """同一个接口的两条路径必须受同一套规则约束。"""
    assert decide_api("backend-alt/me", **SHARED)[0] == decide_api("backend-api/me", **SHARED)[0]


def test_生成接口不在这里转发():
    """生成走专用链路（配额、扣次、流式），不能从通用转发口溜过去。"""
    assert decide_api("backend-api/f/conversation", **SHARED)[0] == "deny"
    assert decide_api("backend-api/conversation", **SHARED)[0] == "deny"


# ---------------------------------------------------------------- 身份投影

BOOTSTRAP = (
    '<!doctype html><html><body><div id="root"></div>'
    '<script id="client-bootstrap" type="application/json">'
    '{"session":{"accessToken":"eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.real-real-real",'
    '"sessionToken":"eyJhbGciOiJSUzI1NiJ9.session-real-real",'
    '"user":{"id":"user-realID123","email":"owner@example.com","name":"Real Owner"},'
    '"account":{"id":"0f8b1c2d-3e4a-5b6c-7d8e-9f0a1b2c3d4e"}},'
    '"statsigPayload":{"user":{"userID":"user-realID123","email":"owner@example.com"},'
    '"nested":{"deep":{"accessToken":"eyJhbGciOiJSUzI1NiJ9.leaked-leaked"}}}}'
    '</script></body></html>'
)


def test_启动数据里的凭据被清空():
    out = scrub_bootstrap_html(BOOTSTRAP, mode="scrub", identity=IDENTITY)
    assert "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.real-real-real" not in out
    assert "session-real-real" not in out
    assert "leaked-leaked" not in out, "嵌套层里的凭据也要清"


def test_启动数据里的身份被替换():
    out = scrub_bootstrap_html(BOOTSTRAP, mode="scrub", identity=IDENTITY)
    assert "owner@example.com" not in out
    assert "Real Owner" not in out
    assert "abc@mirror.invalid" in out


def test_持有者邮箱换个键名也照样遮住():
    """**这是在线上抓到的，两个都不是叫 `email` 的键。**

    线上验收报「页面里没有上游账号的身份」不通过，顺着找到两处：
    `auth.reauthenticationParams.login_hint`（一个普通字符串值），以及一段被
    **序列化成字符串的 JSON**（`{"email":…,"ip":…}`）——后者在解析外层 JSON 时
    只是一个字符串，键名规则根本看不见里面。所以改成按**形状**认。
    """
    payload = {
        "auth": {
            "reauthenticationParams": {"reauth": "password",
                                       "connection": "google-oauth2",
                                       "login_hint": "owner@example.com"},
            "nested": '{"segment_id":"3722","email":"owner@example.com",'
                      '"ip":"203.0.113.9"}',
        }
    }
    out = scrub_value(payload, mode="scrub", identity=IDENTITY)

    assert out["auth"]["reauthenticationParams"]["login_hint"] == "abc@mirror.invalid"
    assert "owner@example.com" not in out["auth"]["nested"]
    assert "203.0.113.9" in out["auth"]["nested"], "只遮邮箱，别把别的字段拆了"


def test_独享档不遮邮箱():
    """独享连身份都不用遮——这条形状规则不能顺手把独享也改了。"""
    payload = {"auth": {"login_hint": "owner@example.com"}}

    out = scrub_value(payload, mode="tokens_only", identity=IDENTITY)

    assert out["auth"]["login_hint"] == "owner@example.com"


def test_启动数据仍然是合法JSON():
    """改写后前端还要能解析——否则页面白屏，用户看到的是我们的故障。"""
    out = scrub_bootstrap_html(BOOTSTRAP, mode="scrub", identity=IDENTITY)
    start = out.index(">", out.index("client-bootstrap")) + 1
    end = out.index("</script>", start)
    payload = json.loads(out[start:end])
    assert payload["session"]["account"]["id"].startswith("workspace-")


def test_独享档保留身份但清凭据():
    """用户 2026-09-30：独享连身份都不用遮。但凭据必须清——
    号会回收再分配，上一任手里的令牌能让下一任的对话被读到。"""
    out = scrub_bootstrap_html(BOOTSTRAP, mode="tokens_only", identity=IDENTITY)
    assert "owner@example.com" in out
    assert "Real Owner" in out
    assert "session-real-real" not in out
    assert "leaked-leaked" not in out


@pytest.mark.parametrize("key", ["accessToken", "sessionToken", "refreshToken", "idToken"])
def test_凭据字段任何层级都清(key):
    payload = {"a": {"b": [{"c": {key: "secret-value"}}]}}
    out = scrub_value(payload, mode="tokens_only", identity=IDENTITY)
    assert out["a"]["b"][0]["c"][key] == ""


def test_接口投影只留列出的字段():
    upstream = {
        "id": "user-real", "email": "owner@example.com", "name": "Real Owner",
        "email_domain_type": "business", "plan_type": "plus",
        "internal_notes": "运营备注", "amr": ["pwd"],
    }
    out = project(upstream, "backend-api/me", mode="scrub", identity=IDENTITY)
    assert set(out) <= {"id", "email_domain_type", "plan_type", "amr"}
    assert "internal_notes" not in out
    assert out["email_domain_type"] == "business"


def test_合成的身份是稳定的():
    """同一个号每次得到同样的合成身份——身份来回跳会触发官方前端重载。"""
    a = scrub_value({"email": "x", "name": "y"}, mode="scrub",
                    identity={"email": "abc@mirror.invalid", "name": "ChatGPT"})
    b = scrub_value({"email": "x", "name": "y"}, mode="scrub",
                    identity={"email": "abc@mirror.invalid", "name": "ChatGPT"})
    assert a == b


def test_身份容器里的裸id被替换():
    """V1 泄漏的另一半：那份页面带着上游形状的用户编号和 UUID 形状的账号编号。
    这两个字段都叫 `id`，只按名字清是清不到的。"""
    payload = {
        "session": {
            "user": {"id": "user-realUpstreamID"},
            "account": {"id": "0f8b1c2d-3e4a-5b6c-7d8e-9f0a1b2c3d4e"},
        },
        "statsig": {"user": {"userID": "user-realUpstreamID"}},
    }
    out = scrub_value(payload, mode="scrub", identity=IDENTITY)
    assert out["session"]["user"]["id"] == IDENTITY["id"]
    assert out["session"]["account"]["id"] == IDENTITY["account_id"]
    assert out["statsig"]["user"]["userID"] == IDENTITY["id"]


def test_对话与消息的id原样保留():
    """裸 `id` 不能按名字全局清——对话、消息、文件、模型的编号都叫 `id`，
    换了它们，对象之间的指认关系就断了，应用当场坏掉。"""
    payload = {
        "conversation": {"id": "68e1a2b3-4c5d-6e7f-8a9b-0c1d2e3f4a5b", "title": "问天气"},
        "message": {"id": "msg-0001", "content": "晴"},
        "file": {"id": "file-abc"},
        "mapping": {"node-1": {"id": "node-1"}},
    }
    out = scrub_value(payload, mode="scrub", identity=IDENTITY)
    assert out["conversation"]["id"] == payload["conversation"]["id"]
    assert out["message"]["id"] == "msg-0001"
    assert out["file"]["id"] == "file-abc"
    assert out["mapping"]["node-1"]["id"] == "node-1"
    assert out["conversation"]["title"] == "问天气", "正文不能被碰"


def test_独享档保留身份编号():
    """独享不遮身份，编号也照显——遮了会让界面上的账号信息和设置页对不上。"""
    payload = {"session": {"user": {"id": "user-realUpstreamID"}}}
    out = scrub_value(payload, mode="tokens_only", identity=IDENTITY)
    assert out["session"]["user"]["id"] == "user-realUpstreamID"


def test_独享档仍然清凭据():
    payload = {"session": {"account": {"id": "keep-me", "accessToken": "leaked"}}}
    out = scrub_value(payload, mode="tokens_only", identity=IDENTITY)
    assert out["session"]["account"]["accessToken"] == ""
    assert out["session"]["account"]["id"] == "keep-me"


def test_带查询串的路径和主路径同一个判断():
    """**这条是线上抓到的，它一个人就能让页面整个死掉。**

    官方前端在会话看起来不对时会自己跳到 `/?refresh_account=true` 重新加载。
    带着查询串时这条路径匹配不上主页那条规则，于是被拒——**404、空正文**：
    前端拿不到页面，用户卡在一个什么都没有的页面上。

    顺带把「换个查询串绕过名单」也堵死：`/codex?x=1` 与 `/codex` 同一个判断。
    """
    assert decide_page("/?refresh_account=true", **SHARED).kind == "page"
    assert decide_page("/?x=1#frag", **SHARED).kind == "page"
    assert decide_page("/codex?x=1", **SHARED).kind == "deny"
    assert decide_page("/settings/security?x=1", **SHARED).kind == "deny"
    assert decide_page("/cdn/assets/app.js?v=2", **SHARED).kind == "asset"
