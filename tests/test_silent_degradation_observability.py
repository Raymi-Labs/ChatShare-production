"""用户看得见的降级，必须在我们这一侧留下痕迹。

这个产品最坏的一类故障是**静默**的：用户什么都没看到（或者只看到一句泛化的话），
而我们这边一条能指认成因的记录都没有。2026-09-14 两次实测：

* 深度研究 widget 的沙箱不渲染 —— iframe 停在 24px、页面无异常、我们无日志，
  真正的原因在别人的浏览器缓存里，我们这一侧根本无从判断；
* 一次会话删除回了 404、看上去像前端 bug —— 实际是归属闸里一条**路径形状**假设。

前者的出口是 ``x-sandbox-cache`` 与 ``[sandbox_cache] phase=miss``；这份文件钉的是
后一类：**拒绝与失败发生的那一刻，我们这一侧必须有一行能指认成因的记录**。
每条记录都必须是匿名的（seed、会话 id、上传句柄都是凭据形状的值，原值不入日志），
也必须带够分辨力（哪一道闸、哪个端点、哪个上游），否则「有日志」和「没日志」
在排查时没有区别。
"""

import asyncio
import hashlib
import json

import pytest
from fastapi import HTTPException
from starlette.requests import Request

OWNED = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


def _lines(caplog, needle):
    return [r.getMessage() for r in caplog.records if needle in r.getMessage()]


def _blob(caplog):
    return "\n".join(r.getMessage() for r in caplog.records)


def _anon(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:8]


def _request(path, method="GET", cookies=None, body=b""):
    headers = [(b"host", b"chatshare.tv"), (b"user-agent", b"pytest")]
    if cookies:
        headers.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    if body:
        headers.append((b"content-type", b"application/json"))

    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Future()

    scope = {
        "type": "http", "http_version": "1.1", "method": method,
        "path": path, "raw_path": path.encode(),
        "query_string": b"", "headers": headers, "scheme": "http",
        "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
        "asgi": {"version": "3.0", "spec_version": "2.2"},
    }
    return Request(scope, receive)


# ---------------------------------------------------------------------------
# connector 主机：把 HTTPException 变成裸响应之后，再没有第二个人记录
# ---------------------------------------------------------------------------

class _Send:
    def __init__(self):
        self.messages = []

    async def __call__(self, message):
        self.messages.append(message)

    @property
    def status(self):
        for message in self.messages:
            if message.get("type") == "http.response.start":
                return message["status"]
        return None


def test_the_connector_middleware_records_the_status_the_widget_received(monkeypatch, caplog):
    """中间件没有 FastAPI 的异常处理器：HTTPException 会变成一句纯文本。

    这一步之后，对端拿到状态码与一行字，而我们这边**一行都没有** —— 现象就是
    widget 静默不渲染而日志干净。这条记录是「对端实际收到什么」的唯一出处。

    今天能落到这里的 HTTPException 都先在 ``chatgpt_reverse_proxy`` 里记过
    （502/500 两处），所以这里刻意只留最小一行：状态码 + 路径 + 有界成因。
    """
    from gateway import reverseProxy

    async def _explode(request, path):
        raise HTTPException(status_code=502, detail="Upstream request failed")

    monkeypatch.setattr(reverseProxy, "chatgpt_reverse_proxy", _explode)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    send = _Send()
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "https",
        "path": "/assets/main-abc.js", "raw_path": b"/assets/main-abc.js",
        "query_string": b"", "root_path": "",
        "headers": [(b"host", b"connector-openai-deep-research.chatshare.tv")],
        "client": ("127.0.0.1", 1), "server": ("chatshare.tv", 443),
        "asgi": {"version": "3.0", "spec_version": "2.2"},
    }

    with caplog.at_level("INFO"):
        asyncio.run(reverseProxy.ConnectorHostSandboxMiddleware(None)(scope, receive, send))

    assert send.status == 502, "中间件按原状态码回裸响应（这里只加记录，不改行为）"
    line = _lines(caplog, "[connector_host] phase=error")
    assert line, _blob(caplog)
    assert "status=502" in line[0]
    assert "path=assets/main-abc.js" in line[0]
    assert "Upstream request failed" in line[0], "成因是这条记录唯一的诊断字段"


# ---------------------------------------------------------------------------
# 上游失败：502 / 500 是用户看得见的失败，日志里必须能归因
# ---------------------------------------------------------------------------

@pytest.fixture
def proxied_upstream(monkeypatch):
    """把 ``chatgpt_reverse_proxy`` 的出网点全部替身化（沿用既有用例的做法）。"""
    from gateway import reverseProxy

    class _FakeClient:
        async def close(self):
            return None

        async def discard(self):
            return None

    async def _noop_async(*args, **kwargs):
        return None

    async def _req_token(seed):
        return "req-token-abc"

    monkeypatch.setattr(reverseProxy, "resolve_seed_token", lambda request: "seed-abc")
    monkeypatch.setattr(reverseProxy, "enforce_tier", lambda *a, **k: None)
    monkeypatch.setattr(reverseProxy, "admit_generation", _noop_async)
    monkeypatch.setattr(reverseProxy, "get_real_req_token", _req_token)
    monkeypatch.setattr(reverseProxy, "verify_token", _noop_async)
    monkeypatch.setattr(reverseProxy, "refresh_cached_frontend", _noop_async)
    monkeypatch.setattr(reverseProxy, "get_session_cookie", lambda *a, **k: {})
    monkeypatch.setattr(reverseProxy, "record_usage", lambda *a, **k: None)
    monkeypatch.setattr(reverseProxy, "track_generation_client", lambda *a, **k: None)
    monkeypatch.setattr(reverseProxy, "pick_chatgpt_base_url", lambda: "https://chatgpt.com")
    monkeypatch.setattr(reverseProxy, "get_fp", lambda token: {})
    return reverseProxy


def test_a_failed_upstream_hop_names_the_request_and_the_target(proxied_upstream, monkeypatch, caplog):
    """502 此前只留一个异常类名：用户看到 "Upstream request failed"，而我们这边
    分不清是会话轮询超时还是图片端点连不上 —— 两个端点，两种排查方向。"""
    reverseProxy = proxied_upstream

    async def _refused(*args, **kwargs):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(reverseProxy, "_request_with_retry", _refused)

    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(reverseProxy.chatgpt_reverse_proxy(
                _request("/backend-api/models", cookies={"token": "seed-abc"}), "backend-api/models"))

    assert exc.value.status_code == 502
    line = _lines(caplog, "[reverse_proxy] phase=upstream_error")
    assert line, _blob(caplog)
    assert "kind=ConnectionError" in line[0]
    assert "method=GET" in line[0]
    assert "path=backend-api/models" in line[0]
    assert "base=https://chatgpt.com" in line[0], "打的是哪个上游是定位的一半"


def test_the_gateway_fault_line_carries_method_and_path(proxied_upstream, monkeypatch, caplog):
    """500 是网关自己崩掉那一支：同样是用户可见的失败，没有方法与路径就没有归因的起点。

    直接驱动它：让异常发生在路由装配阶段（任何上游请求之前）。
    """
    reverseProxy = proxied_upstream

    def _broken_fp(token):
        raise RuntimeError("fp blew up")

    # get_fp 在下游被调用多次；这里让它在装配阶段炸，落到最外层的 500 兜底。
    monkeypatch.setattr(reverseProxy, "get_fp", _broken_fp)
    monkeypatch.setattr(reverseProxy, "extract_header_fp", _broken_fp)

    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(reverseProxy.chatgpt_reverse_proxy(
                _request("/backend-api/me", cookies={"token": "seed-abc"}), "backend-api/me"))

    assert exc.value.status_code == 500
    line = _lines(caplog, "[reverse_proxy] phase=failed")
    assert line, _blob(caplog)
    assert "method=GET" in line[0]
    assert "path=backend-api/me" in line[0]


def test_a_transient_retry_names_the_endpoint_it_retried(monkeypatch, caplog):
    """重试是「成功留下」的降级：页面慢、偶发 502 之后自愈。

    「重试过但没有路径」与「没重试」在日志里长得一样，就没人能把它归到某个端点上，
    于是「这个端点今天抖了几次」永远答不上来。
    """
    from gateway import reverseProxy

    class _Client:
        async def request(self, *args, **kwargs):
            raise ConnectionError("connection reset by peer")

        async def discard(self):
            return None

    with caplog.at_level("INFO"):
        with pytest.raises(ConnectionError):
            asyncio.run(reverseProxy._request_with_retry(
                "GET", "https://up.example/backend-api/models", params={}, headers={},
                cookies={}, data=None, max_attempts=2, client_factory=_Client,
                path="backend-api/models"))

    line = _lines(caplog, "[retry] phase=transient")
    assert line, _blob(caplog)
    assert "path=backend-api/models" in line[0]
    assert "method=GET" in line[0]
    assert "attempt=1/2" in line[0]


# ---------------------------------------------------------------------------
# 我们自己的响应缓存：命中的是旧答案，而不是上游这一刻的答案
# ---------------------------------------------------------------------------

def test_a_cache_hit_is_marked_on_the_response(proxied_upstream, monkeypatch):
    """``backend-api/models`` 有 1h TTL：用户看到旧模型列表时，唯一能一眼分辨
    「上游变了」与「我们缓存了」的判据就是这个响应头（与 x-sandbox-cache 同一形状）。

    只加在命中支：未命中是常态（三条可缓存路径之外的一切请求），逐请求写日志
    换不来分辨力，写响应头不改变任何字节。
    """
    from utils import resp_cache
    from gateway.reverseProxy import chatgpt_reverse_proxy

    reverseProxy = proxied_upstream

    class _Upstream:
        headers = {"content-type": "application/json"}
        status_code = 200
        cookies = {}

        async def atext(self):
            return '{"models": []}'

    class _Client:
        async def close(self):
            return None

    async def _answered(*args, **kwargs):
        return _Upstream(), _Client()

    monkeypatch.setattr(reverseProxy, "_request_with_retry", _answered)

    def _one():
        return asyncio.run(chatgpt_reverse_proxy(
            _request("/backend-api/models", cookies={"token": "seed-abc"}), "backend-api/models"))

    resp_cache.invalidate_all()
    try:
        first = _one()
        second = _one()
    finally:
        resp_cache.invalidate_all()

    assert "x-resp-cache" not in first.headers, "未命中是常态，不该被标成命中"
    assert second.headers["x-resp-cache"] == "hit"
    assert second.body == first.body, "命中的必须与冷路径下发同一份字节"


def test_an_upstream_refusal_is_recorded_with_its_status(proxied_upstream, monkeypatch, caplog):
    """上游回 4xx/5xx 时状态码由上游定、响应体原样下发，我们这一侧此前一片空白。

    界面上是「图片不显示 / 轮询没结果 / 按钮点了没反应」，而排查只能靠猜。这条记录
    是「上游对哪个端点回了什么」唯一可查的地方。
    """
    reverseProxy = proxied_upstream

    class _Client:
        async def close(self):
            return None

    class _Refused:
        headers = {"content-type": "application/json"}
        status_code = 404
        cookies = {}

        async def atext(self):
            return '{"detail": "not found"}'

    async def _not_found(*args, **kwargs):
        return _Refused(), _Client()

    monkeypatch.setattr(reverseProxy, "_request_with_retry", _not_found)

    with caplog.at_level("INFO"):
        response = asyncio.run(reverseProxy.chatgpt_reverse_proxy(
            _request("/backend-api/files/x", cookies={"token": "seed-abc"}), "backend-api/files/x"))

    assert response.status_code == 404, "只加记录，不改状态码"
    line = _lines(caplog, "[reverse_proxy] phase=upstream_status")
    assert line, _blob(caplog)
    assert "status=404" in line[0]
    assert "path=backend-api/files" in line[0]
    assert "base=https://chatgpt.com" in line[0]


def test_a_served_turn_is_not_logged_as_a_refusal(proxied_upstream, monkeypatch, caplog):
    """2xx 是常态：这条记录只能出现在错误路径上，否则它就变成热路径噪音。"""
    reverseProxy = proxied_upstream

    class _Client:
        async def close(self):
            return None

    class _Ok:
        headers = {"content-type": "application/json"}
        status_code = 200
        cookies = {}

        async def atext(self):
            return "{}"

    async def _ok(*args, **kwargs):
        return _Ok(), _Client()

    monkeypatch.setattr(reverseProxy, "_request_with_retry", _ok)

    with caplog.at_level("INFO"):
        response = asyncio.run(reverseProxy.chatgpt_reverse_proxy(
            _request("/backend-api/models", cookies={"token": "seed-abc"}), "backend-api/models"))

    assert response.status_code == 200
    assert not _lines(caplog, "phase=upstream_status"), _blob(caplog)


def test_a_refused_trial_says_which_of_the_two_402_causes_it_was(monkeypatch, caplog):
    """402 到用户那里只有一句话，成因却有两种（试用额度用完 / 曾付费已到期）。

    ``TrialDenied.reason`` 是现成的、此前被直接丢在 raise 点上的那份事实。
    """
    from gateway import generation
    from utils import trials

    async def _ctx(token):
        return None

    def _denied(seed):
        raise trials.TrialDenied("subscription_expired")

    monkeypatch.setattr(generation.guard, "acquire_context", _ctx)
    monkeypatch.setattr(trials, "reserve", _denied)

    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(generation.admit_generation(
                _request("/backend-api/f/conversation", method="POST"), "acct-a", "seed-abc"))

    assert exc.value.status_code == 402
    line = _lines(caplog, "[generation] phase=denied")
    assert line, _blob(caplog)
    assert "reason=trial_subscription_expired" in line[0]
    assert "seed-abc" not in _blob(caplog)


# ---------------------------------------------------------------------------
# 会话归属闸：拒绝的成因必须留下（2026-09-14 的删除 404 就出在这里）
# ---------------------------------------------------------------------------

@pytest.fixture
def shared_account(monkeypatch):
    import utils.globals as globals

    monkeypatch.setattr(globals, "seed_map", {
        "seed-owner": {"token": "acct-a", "conversations": [OWNED]},
        "seed-other": {"token": "acct-a", "conversations": [OTHER]},
    }, raising=False)
    return globals.seed_map


def _catch_all(path, method="GET", cookies=None, body=b""):
    import gateway.backend as backend

    return backend.reverse_proxy(
        _request(f"/{path}", method=method, cookies=cookies, body=body), path)


def test_the_ownership_gate_names_itself_and_anonymises_the_ids(shared_account, caplog):
    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(_catch_all(f"backend-api/conversations/{OTHER}",
                                   cookies={"token": "seed-owner"}))

    assert exc.value.status_code == 404
    line = _lines(caplog, "[conversation_gate] phase=denied")
    assert line, _blob(caplog)
    assert "gate=path_ids" in line[0]
    assert f"conversation={_anon(OTHER)}" in line[0]
    assert f"requester={_anon('seed-owner')}" in line[0]


def test_a_refused_conversation_never_puts_the_identifiers_in_the_log(shared_account, caplog):
    """两个 id 都是凭据形状的值，而 ``utils/log_buffer`` 会把日志副本送进管理后台。"""
    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException):
            asyncio.run(_catch_all(f"backend-api/conversation/{OTHER}",
                                   cookies={"token": "seed-owner"}))

    blob = _blob(caplog)
    assert "[conversation_gate] phase=denied" in blob, blob
    assert OTHER not in blob and "seed-owner" not in blob
    assert f"conversation={_anon(OTHER)}" in blob, "但摘要必须留下，否则记录没分辨力"


def test_the_body_ownership_gate_records_the_same_class_of_denial(shared_account, caplog):
    """请求体里的会话 id 属于别人：与路径那一档同因，记录也要在同一片日志里。"""
    body = json.dumps({"conversation_id": OTHER}).encode()

    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(_catch_all("backend-api/conversation", method="POST",
                                   cookies={"token": "seed-owner"}, body=body))

    assert exc.value.status_code == 404
    line = _lines(caplog, "[conversation_gate] phase=denied")
    assert line and "gate=body_id" in line[0], _blob(caplog)


def test_a_banned_path_says_which_gate_refused_it(shared_account, caplog):
    """封禁是有意的，但「意图」不写在日志里就查不出来：用户只看到一个 403。"""
    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(_catch_all("backend-api/accounts/deactivate", method="POST",
                                   cookies={"token": "seed-owner"}))

    assert exc.value.status_code == 403
    line = _lines(caplog, "[path_gate] phase=denied")
    assert line and "reason=banned_path" in line[0], _blob(caplog)


@pytest.mark.parametrize("path", [
    "backend-api/share/v2/create",     # 实测端点：点一次 Share 抓到的就是它
    "backend-api/share/v2/anything",   # 同前缀的兄弟一并封掉 —— 判据是 re.match 前缀
])
def test_share_is_refused_so_no_dead_link_is_handed_out(shared_account, path):
    """上游的分享链接是公开的，而在镜像上它谁也打不开。

    `/share/<id>` 不在前端路径表里（那里只有 `c/<uuid>`），没有 Seed 的访客会拿到一行裸
    JSON 401，已登录的镜像用户又被按 Seed 的会话归属挡在 404 —— 也就是说，分享出去的是
    一条**死链**。与其让用户把死链发给别人，不如在这里明确拒绝（临时决定；真做匿名只读
    分享要另起一条只读渲染路径，见 ``banned_paths`` 里的注释）。
    """
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_catch_all(path, method="POST", cookies={"token": "seed-owner"}))

    assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# 档位执行：402 / 403 / 429 到用户那里都是「用不了」，成因必须分得开
# ---------------------------------------------------------------------------

def test_a_missing_subscription_is_recorded_as_such(monkeypatch, caplog):
    from utils import seed_lifecycle, tiers

    monkeypatch.setattr(tiers, "resolve_user_tier", lambda seed: "")
    # 402 这一档只判「有没有有效订单」，冻结那一步不是本用例的对象。
    monkeypatch.setattr(seed_lifecycle, "freeze_if_expired", lambda seed: None)

    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            tiers.enforce_tier("seed-abc")

    assert exc.value.status_code == 402
    line = _lines(caplog, "[tiers] phase=denied")
    assert line and "reason=no_subscription" in line[0], _blob(caplog)
    assert f"seed={_anon('seed-abc')}" in line[0]
    assert "seed-abc" not in _blob(caplog)


def test_a_model_outside_the_tier_names_the_model(monkeypatch, caplog):
    from utils import tiers

    monkeypatch.setattr(tiers, "resolve_user_tier", lambda seed: "free")

    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            tiers.enforce_tier("seed-abc", "gpt-5-5-pro")

    assert exc.value.status_code == 403
    line = _lines(caplog, "[tiers] phase=denied")
    assert line, _blob(caplog)
    assert "reason=model_not_in_tier" in line[0]
    assert "model=gpt-5-5-pro" in line[0]
    assert "tier=free" in line[0]


def test_an_exhausted_quota_names_the_numbers(monkeypatch, caplog):
    from utils import tiers

    monkeypatch.setattr(tiers, "resolve_user_tier", lambda seed: "free")
    monkeypatch.setattr(tiers, "user_usage_total", lambda seed, tier_id: 50)

    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            tiers.enforce_tier("seed-abc")

    assert exc.value.status_code == 429
    line = _lines(caplog, "[tiers] phase=denied")
    assert line, _blob(caplog)
    assert "reason=quota_exhausted" in line[0]
    assert "used=50" in line[0] and "limit=50" in line[0]


# ---------------------------------------------------------------------------
# 上传句柄：界面只说「上传失败」，成因只可能在这一侧
# ---------------------------------------------------------------------------

def test_an_unknown_upload_handle_is_refused_with_a_reason(caplog):
    from gateway import resource_proxy

    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(resource_proxy.proxy_resource_upload(
                _request("/backend-api/resource/upload/never-minted",
                         cookies={"token": "seed-abc"}),
                "never-minted"))

    assert exc.value.status_code == 404
    line = _lines(caplog, "[resource_proxy] phase=denied")
    assert line and "reason=unknown" in line[0], _blob(caplog)
    assert "never-minted" not in _blob(caplog), "句柄本身就是能力凭据"


def test_another_session_upload_handle_is_refused_as_foreign(caplog, monkeypatch):
    """句柄隔离不是 404 而是 403：这是越权，不是「没找到」。"""
    from gateway import resource_proxy

    handle = resource_proxy.register_upload_url(
        "https://files.oaiusercontent.com/files/x/raw?sas=secret", "seed-owner", "acct-a")
    assert handle

    try:
        with caplog.at_level("INFO"):
            with pytest.raises(HTTPException) as exc:
                asyncio.run(resource_proxy.proxy_resource_upload(
                    _request(f"/backend-api/resource/upload/{handle}",
                             cookies={"token": "seed-other"}),
                    handle))
    finally:
        resource_proxy._handles.pop(handle, None)

    assert exc.value.status_code == 403
    line = _lines(caplog, "[resource_proxy] phase=denied")
    assert line and "reason=forbidden" in line[0], _blob(caplog)
    assert handle not in _blob(caplog)


# ---------------------------------------------------------------------------
# 沙箱留档：写不进去是静默的，一直到上游坏掉那一刻才表现为「没有副本可回放」
# ---------------------------------------------------------------------------

@pytest.fixture
def store_root(tmp_path, monkeypatch):
    from gateway import sandbox_cache

    root = tmp_path / "sandbox_cache"
    monkeypatch.setattr(sandbox_cache, "CACHE_ROOT", str(root))
    return root


def test_a_refused_archive_write_is_recorded(store_root, monkeypatch, caplog):
    """留档没写成与「字节没变」在下发侧是同一格（x-sandbox-cache: unchanged），
    但后果相反：前者意味着上游下次抽风时没有副本可回放。"""
    from gateway import sandbox_cache

    monkeypatch.setattr(sandbox_cache, "MAX_ENTRY_BYTES", 8)

    with caplog.at_level("INFO"):
        assert sandbox_cache.store("https://up.example", "assets/big.js",
                                   "x" * 64, "text/javascript") is False

    line = _lines(caplog, "[sandbox_cache] phase=store_refused")
    assert line, _blob(caplog)
    assert "reason=oversized" in line[0]
    assert "path='assets/big.js'" in line[0]


def test_a_failed_archive_write_is_recorded(store_root, monkeypatch, caplog):
    """磁盘写不进去同样是静默的：调用方只看到 False，照常下发字节。"""
    from gateway import sandbox_cache

    blocker = store_root.parent / "not-a-directory"
    blocker.write_text("in the way")
    monkeypatch.setattr(sandbox_cache, "CACHE_ROOT", str(blocker / "cache"))

    with caplog.at_level("INFO"):
        assert sandbox_cache.store("https://up.example", "assets/a.js",
                                   "body{}", "text/javascript") is False

    line = _lines(caplog, "[sandbox_cache] phase=store_failed")
    assert line, _blob(caplog)
    assert "path='assets/a.js'" in line[0]


# ---------------------------------------------------------------------------
# 转接 socket：被拒的 socket 在浏览器侧只有一个什么都不说的 close
# ---------------------------------------------------------------------------

class _FakeWebSocket:
    def __init__(self, cookies):
        self.cookies = cookies
        self.closed_with = None
        self.accepted = False

    async def close(self, code=1000):
        self.closed_with = code

    async def accept(self):
        self.accepted = True


def test_a_socket_with_no_seed_says_why_it_closed(caplog):
    """页面自己构造的 socket 被拒时，浏览器侧只有一次静默 close ——
    「进度永远不更新」与「转接没落地」在观测上是同一件事。"""
    from gateway import ws_relay

    ws = _FakeWebSocket(cookies={})
    with caplog.at_level("INFO"):
        asyncio.run(ws_relay.relay_user_socket(ws, "p0/ws/user/x"))

    assert ws.closed_with == 1008
    line = _lines(caplog, "[ws_relay] no Seed cookie")
    assert line, _blob(caplog)
    assert not ws.accepted


def test_a_socket_refused_for_a_missing_upstream_says_so(caplog, monkeypatch):
    from gateway import ws_relay
    from utils.configs import UpstreamNotConfigured

    async def _egress(seed):
        return "acct-test", None, "safari15_3"

    def _unconfigured():
        raise UpstreamNotConfigured()

    monkeypatch.setattr(ws_relay, "_account_egress", _egress)
    monkeypatch.setattr(ws_relay, "pick_chatgpt_base_url", _unconfigured)

    ws = _FakeWebSocket(cookies={"token": "seed-1"})
    with caplog.at_level("INFO"):
        asyncio.run(ws_relay.relay_user_socket(ws, "p0/ws/user/x"))

    assert ws.closed_with == 1011
    line = _lines(caplog, "[ws_relay] no upstream configured")
    assert line, _blob(caplog)
    assert "seed-1" not in _blob(caplog)


def test_history_reopen_avoids_upstream_429_and_continuation_reread(proxied_upstream, monkeypatch):
    """Real proxy call site: cold 200, upstream rejects a duplicate detail GET."""
    from gateway import work_policy
    reverse = proxied_upstream
    calls = []
    detail = {'conversation_id': OWNED, 'conversation_origin': None, 'async_status': None,
              'current_node': 'answer', 'messages': [{'id': 'answer', 'author': {'role': 'assistant'},
              'status': 'finished_successfully', 'end_turn': True, 'recipient': 'all',
              'content': {'content_type': 'text', 'parts': ['private answer']}}]}
    class Client:
        async def close(self): pass
    class Upstream:
        headers = {'content-type': 'application/json'}
        cookies = {}
        def __init__(self, status): self.status_code = status
        async def atext(self):
            return json.dumps(detail if self.status_code == 200 else {'detail': 'Too many requests'})
    async def load(*args, **kwargs):
        calls.append(1)
        return Upstream(200 if len(calls) == 1 else 429), Client()
    monkeypatch.setattr(reverse, '_request_with_retry', load)
    path = 'backend-api/conversations/' + OWNED
    async def run():
        first = await reverse.chatgpt_reverse_proxy(_request('/'+path, cookies={'token':'history-test-owner'}), path)
        second = await reverse.chatgpt_reverse_proxy(_request('/'+path, cookies={'token':'history-test-owner'}), path)
        assert first.status_code == second.status_code == 200
        assert first.body == second.body
        assert second.headers['x-history-cache'] == 'hit'
        assert len(calls) == 1
        assert (work_policy._scope('req-token-abc', 'https://chatgpt.com', {}), OWNED) in work_policy._conversations
    asyncio.run(run())
