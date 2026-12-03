"""反爬挑战不得把健康账号写进错误列表，且挑战本身要就地重试。

背景（2026-09-13 实测）：冷启动后第一个页面请求走到 ``sess2ac``，上游回
``403 + text/html``（Cloudflare 挑战页，body_len=9064）。旧代码把该账号写进
``globals.error_token_list`` 并持久化 —— 一次瞬时抖动就把健康账号长期踢出号池；
1 秒后重试即 200 成功，说明账号本身完好。

判据收在 ``utils.upstream_challenge`` 一个地方（同一个上游语义原本有两套判据：
``gateway/frontend_sync.py`` 要求 ``cf-mitigated: challenge`` 头且重试一次，
这里接受无头 HTML 且不重试 —— 下次改一处忘另一处就是回归源）。

本文件钉死三件事：判据本身、挑战不入错误列表、以及**重试**（把这一次的代价
甩给浏览器，等于每次抖动都要用户自己按一次重试）。
"""
import pytest
from fastapi import HTTPException

from chatgpt import refreshToken
from utils.upstream_challenge import CHALLENGE_RETRIES, is_bot_challenge
import utils.globals as globals

CHALLENGE_BODY = "<!DOCTYPE html><html><head><title>Just a moment...</title></head></html>"


@pytest.mark.parametrize("status,ctype,body,headers,expected", [
    # 挑战：状态码像拒绝，载荷是 HTML
    (403, "text/html; charset=UTF-8", CHALLENGE_BODY, {}, True),
    (403, "text/html", CHALLENGE_BODY, {"cf-mitigated": "challenge"}, True),
    (429, "text/html", CHALLENGE_BODY, {}, True),
    (503, "text/html", "<html>maintenance</html>", {}, True),
    (403, "", "<html>x</html>", {}, True),
    # 鉴权失败：JSON 载荷或 401
    (401, "application/json", '{"error":"unauthorized"}', {}, False),
    (401, "text/html", CHALLENGE_BODY, {}, False),
    (403, "application/json; charset=utf-8", '{"detail":"forbidden"}', {}, False),
    (403, "application/json", "{}", {"cf-mitigated": "challenge"}, False),
    # 成功 / 其它状态码
    (200, "text/html", "<html>ok</html>", {}, False),
    (302, "text/html", "", {}, False),
])
def test_challenge_classification(status, ctype, body, headers, expected):
    assert is_bot_challenge(status, ctype, body, headers) is expected


class _Resp:
    def __init__(self, status, ctype, text, headers=None):
        self.status_code = status
        self.text = text
        self.headers = {"content-type": ctype, **(headers or {})}
        self.cookies = {}


class _Client:
    """Returns the given responses in order; the last one repeats."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    async def get(self, *_args, **_kwargs):
        i = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return self._responses[i]

    async def close(self):
        pass


async def _call(monkeypatch, responses):
    client = _Client(responses)
    monkeypatch.setattr(refreshToken, "Client", lambda **_kw: client)
    monkeypatch.setattr(refreshToken, "get_bound_proxy", lambda _t: None)
    monkeypatch.setattr(refreshToken, "proxy_url_list", [])
    monkeypatch.setattr(refreshToken, "persist_error_tokens", lambda: None)
    monkeypatch.setattr(refreshToken, "persist_refresh_map", lambda: None)
    monkeypatch.setattr(refreshToken, "asyncio", refreshToken.asyncio)
    monkeypatch.setattr(globals, "refresh_map", {})
    monkeypatch.setattr(globals, "error_token_list", [])
    try:
        token = await refreshToken.fetch_session_access_token("sess-secret-material")
        return token, client, None
    except HTTPException as e:
        return None, client, e


@pytest.mark.asyncio
async def test_challenge_does_not_poison_the_error_list(monkeypatch):
    """403 + HTML 重试后仍然挑战：请求以 503 失败，但账号不进错误列表。"""
    _, client, err = await _call(monkeypatch, [_Resp(403, "text/html; charset=UTF-8", CHALLENGE_BODY)])
    assert err is not None and err.status_code == 503
    assert globals.error_token_list == [], "反爬挑战不应把账号标记为失效"
    assert client.calls == CHALLENGE_RETRIES, "挑战必须按预算重试，而不是一次就放弃"


@pytest.mark.asyncio
async def test_a_transient_challenge_is_retried_in_place(monkeypatch):
    """一次挑战、随后成功：用户不该为上游抖一下而自己按重试。"""
    ok = _Resp(200, "application/json", '{"accessToken": "AT-OK"}')
    result, client, err = await _call(
        monkeypatch, [_Resp(403, "text/html", CHALLENGE_BODY), ok])
    assert err is None
    assert result[0] == "AT-OK", "重试后应当拿到 access token"
    assert client.calls == 2


@pytest.mark.asyncio
async def test_real_auth_failure_still_poisons_the_error_list(monkeypatch):
    """401：账号确实失效，必须继续入错误列表，且不该白重试。"""
    _r, client, err = await _call(monkeypatch, [_Resp(401, "application/json", '{"error":"nope"}')])
    assert err.status_code == 503
    assert len(globals.error_token_list) == 1
    assert client.calls == 1, "鉴权失败不是挑战，重试没有意义"


@pytest.mark.asyncio
async def test_json_forbidden_still_poisons_the_error_list(monkeypatch):
    """403 + JSON 是鉴权语义的拒绝，同样算账号失效。"""
    _r, client, err = await _call(
        monkeypatch, [_Resp(403, "application/json", '{"detail":"forbidden"}')])
    assert err.status_code == 503
    assert len(globals.error_token_list) == 1
    assert client.calls == 1
