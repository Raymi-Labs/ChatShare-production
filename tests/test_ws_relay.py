"""The user socket is terminated here, not at the upstream.

Measured 2026-09-14 (B8).  A turn the upstream hands off is delivered over the
socket that ``GET /backend-api/celsius/ws/user`` advertises.  The official
frontend dialled the upstream host directly -- and this product exists because
its users cannot reach that host.  In one instrumented session the socket was
constructed five times over ~50s and never fired ``open``, ``error`` or
``close``; a manual ``new WebSocket(...)`` sat at ``readyState`` 0 for the whole
window, because the packets are dropped rather than refused.  The handoff was
never followed and the turn died on screen as "Something went wrong" -- at the
composer's default thinking effort.

After the relay: one construction, one ``open``, 0 errors, and the answer
rendered on screen at the same setting.

Two things here are worth pinning beyond the URL rewrite itself:

* the rewrite route must be registered *before* ``gateway.backend``'s greedy
  ``/{path:path}`` catch-all, or it silently never matches -- a regression that
  costs nothing at import time and breaks the feature completely;
* the relay must refuse a caller with no Seed, because the socket carries a
  shared account's event stream.
"""

import asyncio
import json

import pytest
from starlette.datastructures import URL

from gateway import ws_relay


def _request(host="mirror.example", scheme="https", path="/backend-api/celsius/ws/user",
             extra_headers=None):
    class _Req:
        url = URL(f"{scheme}://{host}{path}")
        headers = dict({"host": host}, **(extra_headers or {}))
    return _Req()


# ---------------------------------------------------------------------------
# The rewrite: origin changes, nothing else does.
# ---------------------------------------------------------------------------

def test_the_advertised_socket_is_moved_to_this_host_and_keeps_its_path():
    url = "wss://ws.chatgpt.com/p0/ws/user/user-abc?verify=123"
    out = ws_relay.advertised_websocket_url(url, _request())
    assert out == "wss://mirror.example/backend-api/celsius/ws-relay/p0/ws/user/user-abc?verify=123"


def test_the_scheme_follows_the_page_so_a_plain_http_page_can_connect():
    url = "wss://ws.chatgpt.com/p0/ws/user/x?verify=1"
    out = ws_relay.advertised_websocket_url(url, _request(scheme="http"))
    assert out.startswith("ws://mirror.example/"), "an http page cannot open a wss:// socket to itself"
    assert "wss://" not in out


def test_the_scheme_comes_from_the_browser_not_from_uvicorn():
    """TLS 终止在反代时，uvicorn 看到 http 而浏览器用的是 https。

    拿 uvicorn 的 scheme 去拼地址，就会对一个 https 页面宣告 ``ws://`` —— 混合内容
    被浏览器直接拒绝，而拒绝是 ``new WebSocket(...)`` 里的同步抛出：调用方只看到一个
    **既不打开、也不报错**的 socket，只能重试。实测生产 2026-09-14：页面 `https:`、
    宣告 `ws:`、页面侧 7 次构造 0 次事件，深度研究的过程展示完全不刷新。
    """
    url = "wss://ws.chatgpt.com/p0/ws/user/x?verify=1"
    out = ws_relay.advertised_websocket_url(
        url, _request(scheme="http", extra_headers={"x-forwarded-proto": "https"}))
    assert out.startswith("wss://"), out


def test_a_forwarded_scheme_list_uses_its_first_entry():
    """反代可能给出 ``https, http``；第一个才是客户端实际用的。"""
    url = "wss://ws.chatgpt.com/p0/ws/user/x?verify=1"
    out = ws_relay.advertised_websocket_url(
        url, _request(scheme="http", extra_headers={"x-forwarded-proto": "https, http"}))
    assert out.startswith("wss://"), out


@pytest.mark.parametrize("url", ["", "not-a-url", "https://chatgpt.com/x", None])
def test_anything_that_is_not_a_socket_url_is_left_alone(url):
    assert ws_relay.advertised_websocket_url(url, _request()) == url


# ---------------------------------------------------------------------------
# The relay's own boundary.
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


def test_a_socket_with_no_seed_is_refused_before_anything_is_connected():
    """The socket carries a shared account's stream; an anonymous caller gets nothing."""
    ws = _FakeWebSocket(cookies={})
    asyncio.run(ws_relay.relay_user_socket(ws, "p0/ws/user/x"))

    assert ws.closed_with == 1008
    assert not ws.accepted, "must not accept before a Seed is known"


def test_a_seed_with_no_bound_account_is_refused(monkeypatch):
    import utils.globals as globals

    monkeypatch.setattr(globals, "seed_map", {}, raising=False)
    ws = _FakeWebSocket(cookies={"token": "seed-with-no-binding"})
    asyncio.run(ws_relay.relay_user_socket(ws, "p0/ws/user/x"))

    assert ws.closed_with == 1011
    assert not ws.accepted


# ---------------------------------------------------------------------------
# The registration-order invariant.
# ---------------------------------------------------------------------------

def test_the_rewrite_route_is_declared_before_the_catch_all():
    """A route added after the catch-all never matches, and nothing complains.

    This is the shape of defect that survives review: the code is correct, the
    import is there, and the feature is simply dead.  Asserted on the source
    order rather than on ``app.routes``, because the test environment disables
    the gateway (``tests/conftest.py`` sets ``ENABLE_GATEWAY=false``), so the
    routes are not all registered together here.
    """
    import inspect

    import gateway.backend as backend

    source = inspect.getsource(backend)
    rewrite = source.index('@app.get("/backend-api/celsius/ws/user")')
    catch_all = source.index('@app.api_route("/{path:path}"')

    assert rewrite < catch_all, "the rewrite owns this path only if it is declared first"


def test_the_relay_route_exists_and_is_a_websocket_route():
    import app as application

    import gateway.ws_relay  # noqa: F401  -- registers the route

    kinds = {getattr(route, "path", None): type(route).__name__
             for route in application.app.routes}
    prefix = ws_relay.RELAY_PATH_PREFIX + "/{rest:path}"

    assert kinds.get(prefix) == "APIWebSocketRoute"


def test_the_relay_module_registers_no_http_route():
    """It is imported for its socket; an HTTP route here would race the catch-all."""
    import gateway.ws_relay  # noqa: F401

    assert not hasattr(ws_relay, "celsius_ws_user"), \
        "the rewrite route belongs in gateway/backend.py, ahead of the catch-all"


def test_the_upstream_socket_origin_is_derived_not_hardcoded(monkeypatch):
    """The mirror only ever hands out its own host, so upstream's is derived."""
    monkeypatch.setattr(ws_relay, "pick_chatgpt_base_url", lambda: "https://chatgpt.com")
    assert ws_relay._upstream_ws_base() == "wss://ws.chatgpt.com"

    monkeypatch.setattr(ws_relay, "pick_chatgpt_base_url", lambda: "https://ws.example.net")
    assert ws_relay._upstream_ws_base() == "wss://ws.example.net", "must not double the ws. prefix"


@pytest.mark.parametrize("command", [
    {"type": "connect"},
    {"type": "connect", "presence": {"type": "presence", "state": "foreground"}},
])
def test_observed_research_and_parent_connect_shapes(command):
    # Official research iframe omits presence; the parent still supplies it.
    assert ws_relay.is_pubsub_frame(json.dumps([{"id": 7, "command": command}]))


@pytest.mark.parametrize("command", [
    {}, {"presence": {"type": "presence", "state": "foreground"}},
    {"type": "connect", "extra": True}, {"type": "connect", "presence": None},
    {"type": "connect", "presence": {"type": "presence", "state": "invalid"}},
    {"type": "connect", "presence": {"type": "presence", "state": "foreground", "model": "work"}},
    {"type": "work"}, {"type": "generate"}, {"type": "connect", "messages": []},
])
def test_connect_shape_extension_does_not_allow_arbitrary_commands_or_partial_batches(command):
    valid = {"id": 1, "command": {"type": "connect", "presence": {
        "type": "presence", "state": "foreground"}}}
    invalid = {"id": 2, "command": command}
    assert not ws_relay.is_pubsub_frame(json.dumps([invalid]))
    assert not ws_relay.is_pubsub_frame(json.dumps([valid, invalid]))
