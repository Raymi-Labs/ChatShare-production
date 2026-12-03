"""多维健康探测：逐维取证、有界失败、以及「服务路径死了不再被 AT 的 200 掩盖」。

判据（与 utils/fleet_health.py 的模块 docstring 一一对应）：

  1. 凭据维 = access token 有效（``/backend-api/me`` 身份一致）**且**官网会话能当场
     换出新的 access token。后者是 RT/ST 这条独立失效路径的唯一证据；
  2. 服务路径维 = ``POST /backend-api/conversation/init`` 被接受。这是本次事故的
     修复点：AT 还能返回 200 不等于这条链路还活着；
  3. 能力维 = ``limits_progress[]`` 的按功能剩余额度。耗尽如实标记该功能不可用，
     **不**改账号状态（准入规则不由探测器改写）；
  4. 有界失败：端点不存在 / 429 / 5xx / 超时 / 反爬挑战一律 unknown —— 那是关于
     探针的事实，不是关于账号的证据，不得把账号判成不可用；
  5. 逐维记录落在 ``get_last_dimensions`` 并由扫描落库；记录里不得出现任何凭据。

隔离：Client 全替身（不发网络请求），store 读写打桩；只有明确标注的用例使用真实
SQLite（``db`` fixture，临时文件）。
"""

import asyncio
import base64
import json
import logging
import time

import pytest

import utils.configs as configs
import utils.globals as globals
from utils import fleet_health, store

USER_ID = "user-testonly-dim"
ACCOUNT_ID = "acc-testonly-dim"
OTHER_USER_ID = "user-testonly-other"

AT_TOKEN = "eyJhbGciOiJIUzI1NitestonlyDIM0001"
SESSION_TOKEN = "sess-" + ".".join(["segment%02d" % i for i in range(12)])
MULTI_CHUNK_SESSION = "sess-" + "|||".join(["chunk-one", "chunk-two", "chunk-three"])
TEST_NET_PROXY = "http://dimuser:dimsecret@203.0.113.9:8080"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _access_token(user_id=USER_ID, account_id=ACCOUNT_ID, exp=None):
    claims = {
        "sub": f"auth0|{user_id}",
        "iat": int(time.time()) - 60,
        "exp": exp if exp is not None else int(time.time()) + 3600,
        "https://api.openai.com/auth": {
            "chatgpt_plan_type": "pro",
            "chatgpt_account_id": account_id,
            "chatgpt_user_id": user_id,
        },
        "https://api.openai.com/profile": {"email": "owner@example.com"},
    }
    seg = lambda d: _b64url(json.dumps(d, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{seg({'alg': 'HS256', 'typ': 'JWT'})}.{seg(claims)}.testsig"


class _Resp:
    def __init__(self, status_code=200, body=None, content_type="application/json", text=None):
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self._body = body
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")

    def json(self):
        if self._body is None:
            raise ValueError("no json body")
        return self._body


class _SpyClient:
    """按 URL 分派的 Client 替身：/me、/api/auth/session、conversation/init 各可独控。"""

    instances = []
    me_response = None
    me_error = None
    session_response = None
    session_error = None
    service_response = None
    service_error = None

    def __init__(self, proxy=None, timeout=15, verify=True, impersonate="safari15_3"):
        self.proxy = proxy
        self.impersonate = impersonate
        self.requests = []
        self.closed = 0
        self.discarded = 0
        type(self).instances.append(self)

    async def get(self, url, headers=None, timeout=None, **kwargs):
        self.requests.append({"url": url, "headers": dict(headers or {}), "method": "GET"})
        if url.endswith('/') or url.endswith('/gpts/mine'):
            return _Resp(text=_website_html(_access_token()))
        if "/api/auth/session" in url:
            if type(self).session_error is not None:
                raise type(self).session_error
            return type(self).session_response
        if type(self).me_error is not None:
            raise type(self).me_error
        return type(self).me_response

    async def post(self, url, headers=None, json=None, timeout=None, **kwargs):
        self.requests.append({"url": url, "headers": dict(headers or {}), "method": "POST",
                              "body": json})
        if type(self).service_error is not None:
            raise type(self).service_error
        return type(self).service_response

    async def close(self):
        self.closed += 1

    async def discard(self):
        self.discarded += 1


_ACCOUNTS: dict = {}
_VERIFY_MAP: dict = {}


def _website_html(access):
    return '<script id="client-bootstrap">' + json.dumps({
        'authStatus': 'logged_in', 'session': {'accessToken': access,
        'account': {'id': ACCOUNT_ID}, 'user': {'id': USER_ID}}}) + '</script>'


async def _fake_verify(token):
    if token in _VERIFY_MAP:
        result = _VERIFY_MAP[token]
        if isinstance(result, Exception):
            raise result
        return result
    return _access_token()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    from gateway import frontend_sync
    monkeypatch.setattr(frontend_sync, '_credentials', lambda token, account: {
        '__Secure-next-auth.session-token': 'synthetic-cookie'})
    globals.antiban_dead_tokens.clear()
    globals.error_token_list.clear()
    globals.token_list = []
    _ACCOUNTS.clear()
    _VERIFY_MAP.clear()
    _SpyClient.instances = []
    _SpyClient.me_response = _Resp(200, {"id": USER_ID, "email": "owner@example.com"})
    _SpyClient.me_error = None
    _SpyClient.session_response = _Resp(200, {"accessToken": _access_token()})
    _SpyClient.session_error = None
    _SpyClient.service_response = _Resp(200, {"limits_progress": [
        {"feature_name": "deep_research", "remaining": 244, "reset_after": "2026-10-12T18:13:05+00:00"},
        {"feature_name": "image_gen", "remaining": 1000, "reset_after": "2026-09-14T19:34:03+00:00"},
    ], "blocked_features": []})
    _SpyClient.service_error = None

    monkeypatch.setattr(fleet_health, "Client", _SpyClient)
    monkeypatch.setattr(fleet_health, "verify_token", _fake_verify)
    monkeypatch.setattr(fleet_health, "get_bound_proxy", lambda token: None)
    monkeypatch.setattr(configs, "proxy_url_list", [])
    monkeypatch.setattr(configs, "chatgpt_base_url_list", ["https://chatgpt.test"])
    monkeypatch.setattr(fleet_health.store, "get_account", lambda token: _ACCOUNTS.get(token))
    monkeypatch.setattr(fleet_health.store, "apply_health_probe",
                        lambda token, expected, status, checked_at: True)
    fleet_health.reset_recovery_state()
    fleet_health.reset_health_stats()
    yield
    _ACCOUNTS.clear()
    fleet_health.reset_recovery_state()


def _healthy(token):
    _ACCOUNTS[token] = {"status": "healthy"}


def _dimensions(token, name):
    return (fleet_health.get_last_dimensions(token) or {}).get("dimensions", {}).get(name, {})


def _requests(method):
    return [r for instance in _SpyClient.instances for r in instance.requests
            if r["method"] == method]


@pytest.mark.parametrize('failure,reason', [
    ('logged_out', 'session_unauthenticated'),
    ('other_account', 'session_identity_mismatch'),
    ('network', 'network_error'),
    ('challenge', 'upstream_challenge'),
    ('classic_missing', 'service_path_failed'),
])
async def test_api_success_cannot_hide_broken_website(monkeypatch, failure, reason):
    original = _SpyClient.get
    async def get(client, url, **kwargs):
        if url.endswith('/') or url.endswith('/gpts/mine'):
            if failure == 'network':
                raise ConnectionError('synthetic private proxy password')
            if failure == 'challenge':
                return _Resp(403, content_type='text/html', text='<html>Just a moment...</html>')
            html = _website_html(_access_token())
            if failure == 'logged_out':
                html = html.replace('logged_in', 'logged_out')
            elif failure == 'other_account':
                html = _website_html(_access_token(account_id='other-account'))
            elif failure == 'classic_missing':
                html = html.replace('"authStatus":', '"auth": {}, "homeModePreferences": {}, "authStatus":')
            return _Resp(text=html)
        return await original(client, url, **kwargs)
    monkeypatch.setattr(_SpyClient, 'get', get)
    _healthy(SESSION_TOKEN)
    status, observed = await fleet_health.check_account_detail(SESSION_TOKEN)
    assert status == 'unhealthy'
    assert observed == reason
    assert _dimensions(SESSION_TOKEN, 'service')['website'] in ('failed', 'unknown')


async def test_website_probe_handles_classic_chat_route(monkeypatch):
    original = _SpyClient.get
    async def get(client, url, **kwargs):
        if url.endswith('/'):
            return _Resp(text=_website_html(_access_token()).replace(
                '"authStatus":', '"auth": {}, "homeModePreferences": {}, "authStatus":'))
        if url.endswith('/gpts/mine'):
            return _Resp(text=_website_html(_access_token()).replace('"authStatus":', '"entryContext": {}, "authStatus":'))
        return await original(client, url, **kwargs)
    monkeypatch.setattr(_SpyClient, 'get', get)
    _healthy(SESSION_TOKEN)
    assert await fleet_health.check_account_detail(SESSION_TOKEN) == ('healthy', 'ok')


def _blob(caplog):
    return "\n".join(r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 1. 凭据维 b：官网会话换票（RT/ST 这条独立失效路径）
# ---------------------------------------------------------------------------

async def test_dead_website_session_is_not_masked_by_a_still_valid_access_token():
    """本次事故的原始形状：/backend-api/me 一直 200（AT 还没过期），而这条凭据的
    官网会话早已被吊销。旧探针只看前者，于是账号持续显示 healthy。"""
    _healthy(SESSION_TOKEN)
    _SpyClient.me_response = _Resp(200, {"id": USER_ID})
    _SpyClient.session_response = _Resp(200, {"user": None})

    status, reason = await fleet_health.check_account_detail(SESSION_TOKEN)

    assert status == "unhealthy"
    assert reason == fleet_health.REASON_SESSION_UNAUTHENTICATED
    assert _dimensions(SESSION_TOKEN, "credential")["status"] == "failed"
    assert _dimensions(SESSION_TOKEN, "credential")["session_exchange"] == "failed"
    assert _dimensions(SESSION_TOKEN, "credential")["access_token"] == "ok"


async def test_session_that_issues_a_token_for_another_account_is_a_failure():
    _healthy(SESSION_TOKEN)
    _SpyClient.session_response = _Resp(
        200, {"accessToken": _access_token(user_id=OTHER_USER_ID)})

    status, reason = await fleet_health.check_account_detail(SESSION_TOKEN)

    assert (status, reason) == ("unhealthy", fleet_health.REASON_SESSION_IDENTITY_MISMATCH)


async def test_session_rejected_with_401_is_a_failure():
    _healthy(SESSION_TOKEN)
    _SpyClient.session_response = _Resp(401, {"detail": "unauthorized"})

    status, reason = await fleet_health.check_account_detail(SESSION_TOKEN)

    assert (status, reason) == ("unhealthy", fleet_health.REASON_UNAUTHORIZED)


async def test_session_that_issues_an_expired_token_is_a_failure():
    """一次刚刚换出来的 AT 已经过期：这条会话没有续期能力了。"""
    _healthy(SESSION_TOKEN)
    _SpyClient.session_response = _Resp(
        200, {"accessToken": _access_token(exp=int(time.time()) - 10)})

    status, reason = await fleet_health.check_account_detail(SESSION_TOKEN)

    assert (status, reason) == ("unhealthy", fleet_health.REASON_SESSION_EXCHANGE_FAILED)


@pytest.mark.parametrize("resp,expected", [
    (_Resp(404, {"detail": "not found"}), fleet_health.REASON_ENDPOINT_UNSUPPORTED),
    (_Resp(429, {"detail": "slow down"}), fleet_health.REASON_RATE_LIMITED),
    (_Resp(500, {"detail": "boom"}), fleet_health.REASON_UPSTREAM_5XX),
    (_Resp(503, None, content_type="text/html", text="<html>cf_chl</html>"),
     fleet_health.REASON_UPSTREAM_CHALLENGE),
    (_Resp(403, None, content_type="text/html", text="<html>blocked</html>"),
     fleet_health.REASON_UPSTREAM_CHALLENGE),
    (_Resp(200, None, content_type="text/html", text="<html>login</html>"),
     fleet_health.REASON_NOT_JSON),
])
async def test_an_unusable_session_probe_endpoint_never_downgrades_the_account(resp, expected):
    """有界失败：端点/网络/挑战都不构成「账号不可用」的证据。"""
    _healthy(SESSION_TOKEN)
    _SpyClient.session_response = resp

    status, reason = await fleet_health.check_account_detail(SESSION_TOKEN)

    assert (status, reason) == ("healthy", fleet_health.REASON_OK)
    assert _dimensions(SESSION_TOKEN, "credential")["session_exchange"] == "unknown"
    assert _dimensions(SESSION_TOKEN, "credential")["session_reason"] == expected
    assert _dimensions(SESSION_TOKEN, "credential")["status"] == "ok"


async def test_session_probe_network_error_is_bounded():
    _healthy(SESSION_TOKEN)
    _SpyClient.session_error = TimeoutError("synthetic secret timeout detail")

    status, reason = await fleet_health.check_account_detail(SESSION_TOKEN)

    assert (status, reason) == ("healthy", fleet_health.REASON_OK)
    assert _dimensions(SESSION_TOKEN, "credential")["session_reason"] == (
        fleet_health.REASON_NETWORK_ERROR)


async def test_session_probe_is_not_applicable_to_access_token_credentials():
    """AT 凭据没有可换的官网会话：这一维如实记 not_applicable，既不是 ok 也不是
    failed —— 假装它被验证过，就是另一条假覆盖。"""
    _healthy(AT_TOKEN)

    status, _ = await fleet_health.check_account_detail(AT_TOKEN)

    assert status == "healthy"
    assert not _requests("GET") or all("/api/auth/session" not in r["url"] for r in _requests("GET"))
    assert _dimensions(AT_TOKEN, "credential")["session_exchange"] == (
        fleet_health.DIM_STATUS_NOT_APPLICABLE)


async def test_the_freshly_exchanged_token_is_the_one_the_service_path_uses():
    """f/conversation 用的就是 refresh_cached_frontend 之后新签发的那一枚 AT。
    用旧缓存 AT 探到的路径不是用户实际走的那条。"""
    _healthy(SESSION_TOKEN)
    cached = _access_token(exp=int(time.time()) + 3600)
    fresh = _access_token(exp=int(time.time()) + 7200)
    _VERIFY_MAP[SESSION_TOKEN] = cached
    _SpyClient.session_response = _Resp(200, {"accessToken": fresh})

    await fleet_health.check_account_detail(SESSION_TOKEN)

    posts = _requests("POST")
    assert posts, "the service path probe must run"
    assert posts[-1]["headers"]["Authorization"] == f"Bearer {fresh}"


async def test_session_cookie_is_chunked_the_way_nextauth_expects():
    """多片会话（JWE 超过 4KB）必须按 ``.0/.1/.2`` 组装，否则一个完全有效的会话会被
    探成无效 —— 一个只由复制粘贴产生的假故障。"""
    _ACCOUNTS[MULTI_CHUNK_SESSION] = {"status": "healthy"}

    await fleet_health.check_account_detail(MULTI_CHUNK_SESSION)

    session_requests = [r for r in _requests("GET") if "/api/auth/session" in r["url"]]
    assert session_requests, "the session exchange must be attempted"
    cookie = session_requests[-1]["headers"]["Cookie"]
    assert "__Secure-next-auth.session-token.0=chunk-one" in cookie
    assert "__Secure-next-auth.session-token.1=chunk-two" in cookie
    assert "__Secure-next-auth.session-token.2=chunk-three" in cookie


# ---------------------------------------------------------------------------
# 2. 服务路径维：AT 的 200 不得掩盖链路已死
# ---------------------------------------------------------------------------

async def test_service_path_failure_is_not_hidden_by_a_valid_access_token():
    _healthy(AT_TOKEN)
    _SpyClient.me_response = _Resp(200, {"id": USER_ID})
    _SpyClient.service_response = _Resp(401, {"detail": "unauthorized"})

    status, reason = await fleet_health.check_account_detail(AT_TOKEN)

    assert (status, reason) == ("unhealthy", fleet_health.REASON_UNAUTHORIZED)
    assert _dimensions(AT_TOKEN, "credential")["status"] == "ok"
    assert _dimensions(AT_TOKEN, "service")["status"] == "failed"


async def test_service_path_403_json_is_a_failure():
    _healthy(AT_TOKEN)
    _SpyClient.service_response = _Resp(403, {"detail": "forbidden"})

    assert await fleet_health.check_account_detail(AT_TOKEN) == (
        "unhealthy", fleet_health.REASON_FORBIDDEN)


async def test_service_path_probe_is_workspace_scoped():
    """服务路径探针必须带 account 归属头，否则探到的不是这个账号的可用性。"""
    _healthy(AT_TOKEN)

    await fleet_health.check_account_detail(AT_TOKEN)

    posts = _requests("POST")
    assert posts
    headers = {k.lower(): v for k, v in posts[-1]["headers"].items()}
    assert headers.get("chatgpt-account-id") == ACCOUNT_ID
    assert headers.get("authorization", "").startswith("Bearer ")
    assert posts[-1]["url"].endswith("/backend-api/conversation/init")


@pytest.mark.parametrize("resp,expected", [
    (_Resp(404, {"detail": "not found"}), fleet_health.REASON_ENDPOINT_UNSUPPORTED),
    (_Resp(400, {"detail": "bad request"}), fleet_health.REASON_ENDPOINT_UNSUPPORTED),
    (_Resp(405, {"detail": "method not allowed"}), fleet_health.REASON_ENDPOINT_UNSUPPORTED),
    (_Resp(429, {"detail": "slow down"}), fleet_health.REASON_RATE_LIMITED),
    (_Resp(500, {"detail": "boom"}), fleet_health.REASON_UPSTREAM_5XX),
    (_Resp(403, None, content_type="text/html", text="<html>cf_chl_opt</html>"),
     fleet_health.REASON_UPSTREAM_CHALLENGE),
    (_Resp(200, None, content_type="text/html", text="<html>login wall</html>"),
     fleet_health.REASON_ENDPOINT_UNSUPPORTED),
    (_Resp(200, ["not", "an", "object"]), fleet_health.REASON_ENDPOINT_UNSUPPORTED),
    (_Resp(200, {"detail": "unexpected shape"}), fleet_health.REASON_ENDPOINT_UNSUPPORTED),
])
async def test_an_unusable_service_endpoint_never_downgrades_the_account(resp, expected):
    """``conversation/init`` 是抓包 surface，不是公开契约。它不在、变了、被挡了，
    都只说明这次拿不到证据 —— 把它当账号失效，正是要修的 bug 的反面。"""
    _healthy(AT_TOKEN)
    _SpyClient.service_response = resp

    status, reason = await fleet_health.check_account_detail(AT_TOKEN)

    assert (status, reason) == ("healthy", fleet_health.REASON_OK)
    assert _dimensions(AT_TOKEN, "service")["status"] == "unknown"
    assert _dimensions(AT_TOKEN, "service")["reason"] == expected


async def test_service_probe_network_error_is_bounded():
    _healthy(AT_TOKEN)
    _SpyClient.service_error = ConnectionResetError("synthetic secret detail")

    assert await fleet_health.check_account_detail(AT_TOKEN) == (
        "healthy", fleet_health.REASON_OK)
    assert _dimensions(AT_TOKEN, "service")["reason"] == fleet_health.REASON_NETWORK_ERROR


async def test_service_probe_is_bounded_when_no_upstream_is_configured(monkeypatch):
    """显式空 base URL：没有探针目标，就不发请求、也不构造客户端，只留一个明确原因。"""
    monkeypatch.setattr(configs, "chatgpt_base_url_list", [])

    service_dim, capabilities_dim = await fleet_health._probe_service_path(
        AT_TOKEN, _access_token(), {"user_id": USER_ID, "account_id": ACCOUNT_ID},
        fleet_health._ProbeTransport(None))

    assert service_dim == {"status": fleet_health.DIM_STATUS_UNKNOWN,
                           "reason": fleet_health.REASON_NO_BASE_URL}
    assert capabilities_dim["status"] == fleet_health.DIM_STATUS_UNKNOWN
    assert _SpyClient.instances == [], "no target means no client"


# ---------------------------------------------------------------------------
# 3. 能力维：按功能额度，耗尽不改账号状态
# ---------------------------------------------------------------------------

async def test_capability_vector_is_recorded_per_feature():
    _healthy(AT_TOKEN)

    status, _ = await fleet_health.check_account_detail(AT_TOKEN)

    assert status == "healthy"
    capabilities = _dimensions(AT_TOKEN, "capabilities")
    assert capabilities["status"] == "ok"
    assert capabilities["features"]["deep_research"]["remaining"] == 244
    assert capabilities["features"]["image_gen"]["reset_after"] == "2026-09-14T19:34:03+00:00"
    assert capabilities["exhausted"] == []
    assert fleet_health.capability_remaining(AT_TOKEN, "deep_research") == 244


async def test_unknown_feature_is_none_not_zero():
    """``None``（没观测到）与 ``0``（确实用完）语义相反，混用会让一次探测失败变成
    一次错误的限流。"""
    _healthy(AT_TOKEN)

    await fleet_health.check_account_detail(AT_TOKEN)

    assert fleet_health.capability_remaining(AT_TOKEN, "file_upload") is None
    assert fleet_health.capability_remaining("never-probed-token", "deep_research") is None


async def test_exhausted_feature_is_marked_without_removing_the_account():
    """准入规则是运营的决定，不是探测器的：额度耗尽的账号仍可接流量，但那一维
    如实记为不可用。"""
    _healthy(AT_TOKEN)
    _SpyClient.service_response = _Resp(200, {"limits_progress": [
        {"feature_name": "deep_research", "remaining": 0},
        {"feature_name": "image_gen", "remaining": 3},
    ], "blocked_features": [{"name": "deep_research", "limit": 250,
                             "description": "monthly"}]})

    status, reason = await fleet_health.check_account_detail(AT_TOKEN)

    assert (status, reason) == ("healthy", fleet_health.REASON_OK)
    capabilities = _dimensions(AT_TOKEN, "capabilities")
    assert capabilities["status"] == "failed"
    assert capabilities["reason"] == fleet_health.REASON_CAPABILITY_EXHAUSTED
    assert capabilities["exhausted"] == ["deep_research"]
    assert capabilities["blocked"] == [{"name": "deep_research", "limit": 250}]
    assert fleet_health.capability_remaining(AT_TOKEN, "deep_research") == 0


async def test_a_service_response_without_a_quota_vector_is_not_reported_as_ok():
    """答了但没有额度向量：这一维没有观测，不能报成「都还有额度」。"""
    _healthy(AT_TOKEN)
    _SpyClient.service_response = _Resp(200, {"default_model_slug": "gpt-5", "type": "init"})

    await fleet_health.check_account_detail(AT_TOKEN)

    capabilities = _dimensions(AT_TOKEN, "capabilities")
    assert capabilities["status"] == "unknown"
    assert capabilities["reason"] == fleet_health.REASON_CAPABILITY_UNAVAILABLE


async def test_malformed_quota_entries_are_skipped_not_guessed():
    _healthy(AT_TOKEN)
    _SpyClient.service_response = _Resp(200, {"limits_progress": [
        {"feature_name": "deep_research", "remaining": "many"},
        {"feature_name": "", "remaining": 5},
        "not-an-object",
        {"feature_name": "image_gen", "remaining": 7},
    ]})

    await fleet_health.check_account_detail(AT_TOKEN)

    features = _dimensions(AT_TOKEN, "capabilities")["features"]
    assert set(features) == {"image_gen"}
    assert features["image_gen"]["remaining"] == 7


# ---------------------------------------------------------------------------
# 4. 旧的证据标准一条都不放松
# ---------------------------------------------------------------------------

async def test_http_200_html_from_me_is_still_a_credential_failure():
    _healthy(AT_TOKEN)
    _SpyClient.me_response = _Resp(200, None, content_type="text/html",
                                   text="<!DOCTYPE html><html>Log in</html>")

    status, reason = await fleet_health.check_account_detail(AT_TOKEN)

    assert (status, reason) == ("unhealthy", fleet_health.REASON_NOT_JSON)
    assert _dimensions(AT_TOKEN, "credential")["status"] == "failed"
    assert _dimensions(AT_TOKEN, "service")["reason"] == fleet_health.REASON_NOT_PROBED
    assert not _requests("POST"), "a failed credential must not spend a service probe"


async def test_me_identity_mismatch_is_still_a_credential_failure():
    _healthy(AT_TOKEN)
    _SpyClient.me_response = _Resp(200, {"id": OTHER_USER_ID})

    status, reason = await fleet_health.check_account_detail(AT_TOKEN)

    assert (status, reason) == ("unhealthy", fleet_health.REASON_IDENTITY_MISMATCH)
    assert not _requests("POST")


async def test_unreadable_credentials_are_recorded_as_a_failed_credential_dimension():
    _healthy(AT_TOKEN)
    _VERIFY_MAP[AT_TOKEN] = _access_token(exp=int(time.time()) - 10)

    status, reason = await fleet_health.check_account_detail(AT_TOKEN)

    assert (status, reason) == ("unhealthy", fleet_health.REASON_TOKEN_EXPIRED)
    assert _dimensions(AT_TOKEN, "credential")["status"] == "failed"


async def test_recovering_accounts_still_need_the_dwell_window(monkeypatch):
    _ACCOUNTS[AT_TOKEN] = {"status": "unhealthy"}
    monkeypatch.setattr(fleet_health, "_RECOVERY_DWELL_SECONDS", 300)

    assert (await fleet_health.check_account_detail(AT_TOKEN, now=1000))[1] == (
        fleet_health.REASON_RECOVERING)
    assert await fleet_health.check_account_detail(AT_TOKEN, now=1301) == (
        "healthy", fleet_health.REASON_OK)


async def test_a_service_path_failure_restarts_the_dwell_clock(monkeypatch):
    """服务路径维失败必须像凭据失败一样重置恢复计时，否则一个半坏的账号会在
    侥幸的一次成功之后被放回流量。"""
    _ACCOUNTS[AT_TOKEN] = {"status": "unhealthy"}
    monkeypatch.setattr(fleet_health, "_RECOVERY_DWELL_SECONDS", 300)
    _SpyClient.service_response = _Resp(200, {"limits_progress": []})

    assert (await fleet_health.check_account_detail(AT_TOKEN, now=1000))[1] == (
        fleet_health.REASON_RECOVERING)

    _SpyClient.service_response = _Resp(401, {"detail": "unauthorized"})
    assert await fleet_health.check_account_detail(AT_TOKEN, now=1200) == (
        "unhealthy", fleet_health.REASON_UNAUTHORIZED)

    _SpyClient.service_response = _Resp(200, {"limits_progress": []})
    assert (await fleet_health.check_account_detail(AT_TOKEN, now=1300))[1] == (
        fleet_health.REASON_RECOVERING)
    assert (await fleet_health.check_account_detail(AT_TOKEN, now=1599))[1] == (
        fleet_health.REASON_RECOVERING), "the clock restarted at 1300"


# ---------------------------------------------------------------------------
# 5. 客户端生命周期与隐私
# ---------------------------------------------------------------------------

async def test_one_client_per_impersonate_is_released_once():
    _healthy(SESSION_TOKEN)

    await fleet_health.check_account_detail(SESSION_TOKEN)

    assert _SpyClient.instances, "the probe must reach upstream"
    for instance in _SpyClient.instances:
        assert instance.closed + instance.discarded == 1
    assert {i.impersonate for i in _SpyClient.instances} == {"safari15_3", "chrome124", "chrome150"}


async def test_a_failed_request_discards_the_whole_batch():
    _healthy(AT_TOKEN)
    _SpyClient.service_error = ConnectionResetError("synthetic detail")

    await fleet_health.check_account_detail(AT_TOKEN)

    assert _SpyClient.instances[-1].discarded >= 1


async def test_cancellation_propagates_and_releases_the_client():
    _healthy(AT_TOKEN)
    _SpyClient.me_error = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await fleet_health.check_account_detail(AT_TOKEN)

    assert _SpyClient.instances[0].discarded == 1


async def test_bad_credentials_issue_no_request_at_all():
    _ACCOUNTS[AT_TOKEN] = {"status": "healthy"}
    _VERIFY_MAP[AT_TOKEN] = "not-a-jwt"

    assert await fleet_health.check_account_detail(AT_TOKEN) == (
        "unhealthy", fleet_health.REASON_TOKEN_MALFORMED)
    assert _SpyClient.instances == []


async def test_dimension_records_and_logs_carry_no_credentials(caplog):
    caplog.set_level(logging.DEBUG)
    _healthy(SESSION_TOKEN)
    fresh = _access_token(exp=int(time.time()) + 7200)
    _SpyClient.session_response = _Resp(200, {"accessToken": fresh,
                                              "user": {"email": "owner@example.com"}})

    await fleet_health.check_account_detail(SESSION_TOKEN)

    blob = _blob(caplog)
    payload = json.dumps(fleet_health.get_last_dimensions(SESSION_TOKEN))
    for secret in (SESSION_TOKEN, fresh, "dimsecret", "203.0.113.9"):
        assert secret not in blob, "a credential leaked into the logs"
        assert secret not in payload, "a credential leaked into the dimension record"
    for size in (8, 12, 16):
        assert SESSION_TOKEN[:size] not in blob
    assert "owner@example.com" not in payload
    assert "owner@example.com" not in blob


async def test_proxy_is_only_the_existing_explicit_binding(monkeypatch):
    _healthy(SESSION_TOKEN)
    monkeypatch.setattr(fleet_health, "get_bound_proxy", lambda token: TEST_NET_PROXY)

    await fleet_health.check_account_detail(SESSION_TOKEN)

    assert _SpyClient.instances
    assert {i.proxy for i in _SpyClient.instances} == {TEST_NET_PROXY}


# ---------------------------------------------------------------------------
# 6. 落库：逐维结论、以及写不进去时不影响判定
# ---------------------------------------------------------------------------

async def test_sweep_persists_dimensions_through_the_real_store(db, monkeypatch):
    store.upsert_account(AT_TOKEN, plan_type="pro", status="healthy")
    monkeypatch.setattr(globals, "token_list", [AT_TOKEN])
    monkeypatch.setattr(fleet_health, "_PACING_SECONDS", 0)

    summary = await fleet_health.check_all_accounts()

    assert summary["healthy"] == 1
    stored = store.get_probe_dimensions(AT_TOKEN)
    assert stored is not None
    assert stored["dimensions"]["service"]["status"] == "ok"
    assert stored["dimensions"]["capabilities"]["features"]["deep_research"]["remaining"] == 244
    assert AT_TOKEN not in json.dumps(stored)


async def test_a_dimension_write_failure_does_not_change_the_verdict(db, monkeypatch):
    store.upsert_account(AT_TOKEN, plan_type="pro", status="healthy")
    monkeypatch.setattr(globals, "token_list", [AT_TOKEN])
    monkeypatch.setattr(fleet_health, "_PACING_SECONDS", 0)

    def _boom(*args, **kwargs):
        raise store.StoreError("synthetic secret storage detail")

    monkeypatch.setattr(store, "set_probe_dimensions", _boom)

    summary = await fleet_health.check_all_accounts()

    assert summary["healthy"] == 1, "一份描述性记录写不进去，不该改变账号的可用性判断"
    assert summary["errors"] == 1
    with store._connect() as conn:
        row = conn.execute("SELECT status FROM accounts WHERE token=?", (AT_TOKEN,)).fetchone()
    assert row is not None and row[0] == "healthy", "账号状态照旧落库"
    stored = store.get_probe_dimensions(AT_TOKEN)
    assert stored is None, "No shared-settings maintenance should run after a health sweep"


def test_dimensions_are_only_written_for_existing_accounts(db):
    assert store.set_probe_dimensions("no-such-account", "{}", 1) is False
    assert store.get_probe_dimensions("no-such-account") is None


def test_dimension_row_follows_a_rotated_token(db):
    store.upsert_account("sess-old", plan_type="pro", status="healthy")
    assert store.set_probe_dimensions("sess-old", json.dumps({"dimensions": {}}), 7) is True

    assert store.rename_account("sess-old", "sess-new") is True

    assert store.get_probe_dimensions("sess-old") is None
    assert store.get_probe_dimensions("sess-new") == {"dimensions": {}}


def test_conversation_history_follows_a_rotated_token(db):
    """续期换掉 token 之后，用户自己的历史不能从列表里消失。

    列表按「跟号走」用**当前**账号 token 过滤（``gateway/backend.py`` 的列表路由），
    而会话行记的是**创建它时那一行**的 token。``rename_account`` 搬了
    ``users.current_account`` 与 ``account_probe_dimensions.token``，唯独漏了
    ``conversations.account`` —— 于是号池续期一次，用户自己的全部历史都变成
    「上一个账号的」，列表整段清空。

    实测 2026-09-14（本地生产等价实例）：两个 seed 的列表同时变成 ``items: []``，
    把这一列搬回当前 token 后两条历史又都回来了。轮换不是切号，历史不该跟着变 ——
    首次撞见时它被误读成「隔离生效」，差点当成好消息。
    """
    store.upsert_account("sess-old", plan_type="pro", status="healthy")
    store.upsert_conversation("conv-rotated", "seed-a", "sess-old", "history", "1", "1")

    assert store.rename_account("sess-old", "sess-new") is True

    rows = store.list_seed_conversations("seed-a")
    assert [r["conv_id"] for r in rows] == ["conv-rotated"]
    assert rows[0]["account"] == "sess-new", "历史必须跟着账号走，不能留在已作废的 token 上"


def test_deleting_an_account_removes_its_dimension_row(db):
    store.upsert_account(AT_TOKEN, plan_type="pro", status="healthy")
    store.set_probe_dimensions(AT_TOKEN, json.dumps({"dimensions": {}}), 7)

    store.delete_account(AT_TOKEN)

    assert store.get_probe_dimensions(AT_TOKEN) is None


# ---------------------------------------------------------------------------
# 7. 端到端：真实 transport 打一个本地上游
#
# 前面的用例把 Client 全替身掉了，验的是判据；这一个不替身，验的是**接线**：
# 路径、请求头、分片 cookie、POST body、响应解析，都由真实 curl_cffi 客户端发出去。
# 没有网络依赖（127.0.0.1），因此可以在任何机器上复现，不依赖生产环境。
# ---------------------------------------------------------------------------

class _DimensionUpstream:
    """最小的 chatgpt.com 替身：只实现探针会打的三条路径，并记录收到的请求。"""

    def __init__(self, access_token):
        self.access_token = access_token
        self.seen = []

    def handle(self, handler):
        import http.server
        seen = self.seen
        access_token = self.access_token

        class _Handler(http.server.BaseHTTPRequestHandler):
            def _json(self, code, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                seen.append(("GET", self.path, dict(self.headers)))
                if self.path == '/':
                    body = _website_html(access_token).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/backend-api/me"):
                    self._json(200, {"id": USER_ID, "email": "owner@example.com"})
                elif self.path.startswith("/api/auth/session"):
                    self._json(200, {"accessToken": access_token})
                else:
                    self._json(404, {"detail": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8") if length else ""
                seen.append(("POST", self.path, dict(self.headers), body))
                if self.path.startswith("/backend-api/conversation/init"):
                    self._json(200, {"limits_progress": [
                        {"feature_name": "deep_research", "remaining": 244,
                         "reset_after": "2026-10-12T18:13:05+00:00"},
                        {"feature_name": "image_gen", "remaining": 1000},
                    ], "blocked_features": []})
                else:
                    self._json(404, {"detail": "not found"})

            def log_message(self, *args):
                pass

        return _Handler


async def test_end_to_end_probe_against_a_local_upstream(monkeypatch):
    import http.server
    import threading

    from utils.Client import Client as RealClient

    upstream = _DimensionUpstream(_access_token(exp=int(time.time()) + 7200))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), upstream.handle(None))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(configs, "chatgpt_base_url_list",
                        [f"http://127.0.0.1:{server.server_address[1]}"])
    # 唯一不替身的地方：真的走 curl_cffi 把请求发出去。
    monkeypatch.setattr(fleet_health, "Client", RealClient)
    _healthy(SESSION_TOKEN)
    try:
        status, reason = await fleet_health.check_account_detail(SESSION_TOKEN)
    finally:
        server.shutdown()

    assert (status, reason) == ("healthy", fleet_health.REASON_OK)
    dimensions = fleet_health.get_last_dimensions(SESSION_TOKEN)["dimensions"]
    assert dimensions["credential"]["session_exchange"] == "ok"
    assert dimensions["service"]["status"] == "ok"
    assert dimensions["capabilities"]["features"]["deep_research"]["remaining"] == 244
    assert dimensions["capabilities"]["features"]["image_gen"]["remaining"] == 1000

    paths = [(method, path) for method, path, *_ in upstream.seen]
    assert ("GET", "/backend-api/me") in paths
    assert ("GET", "/api/auth/session") in paths
    assert ("POST", "/backend-api/conversation/init") in paths

    session_headers = [h for m, p, h, *_ in upstream.seen if p == "/api/auth/session"][0]
    assert session_headers["Cookie"].startswith("__Secure-next-auth.session-token=")
    init_call = [row for row in upstream.seen if row[0] == "POST"][0]
    assert init_call[2]["Authorization"].startswith("Bearer ")
    assert init_call[2]["chatgpt-account-id"] == ACCOUNT_ID
    assert json.loads(init_call[3]) == {"conversation_mode_kind": "primary_assistant"}
