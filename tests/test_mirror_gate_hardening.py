"""W-3: the mirror's mandatory checks are not something a caller can opt out of.

Measured on production, 2026-09-14::

    GET https://chatshare.tv/backend-api/conversation/00000000-0000-...
    no cookie + JWT-shaped Authorization  -> 401, in chatgpt.com's error format
    no cookie + no Authorization          -> 404 {"detail": "Conversation not found"}
    no cookie + non-JWT Authorization     -> 404

The 401 is the proof, not the failure: this gateway answers with ``{"detail":
...}``, so a ``{"error": {"message": "Could not parse your authentication
token", "code": "unauthorized_unknown"}}`` body can only come from upstream.
The request had been forwarded with the caller's own token as the upstream
credential, which means the mirror's conversation-ownership check and the
banned-path table never ran for it.

The gate was keyed on the *shape* of the request -- ``seed or not
has_direct_access_token(token)`` -- and both halves of that shape are chosen by
the caller: send no ``token`` cookie, make Authorization look like a JWT, and
the checks are skipped.  The same shape reached every conversation route,
including the whole-account conversation list.

The exemption itself is legitimate and stays.  ``/{API_PREFIX}/v1/...`` is the
OpenAI-compatible surface: its callers are API clients, they authenticate with
a Bearer token and never carry the mirror's cookie, so their requests must not
be forced through seed ownership.  What changes is that the exemption is
granted per *surface* rather than per request shape.  Both halves are pinned
here: the three production probes must fail closed on the mirror surface, and
the API entry surface must keep working.
"""

import asyncio
import json

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

# ``has_direct_access_token`` accepts a 45-character token or the JWT prefix;
# this is the prefix half, i.e. the exact shape the production probe used.
JWT_SHAPED = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJwcm9iZSJ9.c2lnbmF0dXJl"
PROBE_CONVERSATION = "00000000-0000-0000-0000-000000000000"

# The production API prefix, so the prefixed entry shape is exercised for real
# rather than assumed (`API_PREFIX` is what makes the public path
# ``/{API_PREFIX}/v1/chat/completions``).
API_PREFIX = "h71zniu0qh"


def _request(path, method="GET", cookies=None, authorization=None, body=b""):
    headers = []
    if authorization is not None:
        headers.append((b"authorization", authorization.encode()))
    if cookies:
        headers.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))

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


@pytest.fixture
def seeds(monkeypatch):
    import utils.globals as globals
    monkeypatch.setattr(globals, "seed_map", {
        "seed-owner": {"token": "acct-a", "conversations": ["conv-owned"]},
        "seed-other": {"token": "acct-a", "conversations": []},
    }, raising=False)
    return globals.seed_map


@pytest.fixture
def proxied(monkeypatch):
    """Stand in for the upstream proxy on ``gateway.backend`` and record calls.

    Recording *which* paths were forwarded is the point: the closed hole is
    "the request reached upstream", so a test that only checked the response
    would pass for the wrong reason if the route answered 404 *after* proxying.
    """
    import gateway.backend as backend

    calls = []

    async def _proxy(request, path):
        calls.append(path)
        return Response(content=b'{"ok": true}', media_type="application/json")

    monkeypatch.setattr(backend, "chatgpt_reverse_proxy", _proxy)
    return calls


# ---------------------------------------------------------------------------
# The three production probes, on the route that answered them.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("authorization", [
    f"Bearer {JWT_SHAPED}",   # probe 1: what used to skip every check
    None,                     # probe 2
    "Bearer probe-not-a-jwt",  # probe 3
])
async def test_conversation_probes_fail_closed_without_reaching_upstream(
        seeds, proxied, authorization):
    import gateway.backend as backend

    with pytest.raises(HTTPException) as exc:
        await backend.update_conversation(
            _request(f"/backend-api/conversation/{PROBE_CONVERSATION}", authorization=authorization),
            PROBE_CONVERSATION)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Conversation not found"
    assert proxied == [], "no probe may be forwarded upstream"


@pytest.mark.parametrize("authorization", [f"Bearer {JWT_SHAPED}", None])
async def test_the_catch_all_conversation_route_fails_closed_too(seeds, proxied, authorization):
    """The generic proxy is a second door to the same conversation data."""
    import gateway.backend as backend

    with pytest.raises(HTTPException) as exc:
        await backend.reverse_proxy(
            _request(f"/backend-api/conversation/{PROBE_CONVERSATION}", authorization=authorization),
            f"backend-api/conversation/{PROBE_CONVERSATION}")

    assert exc.value.status_code == 404
    assert proxied == []


async def test_patch_cannot_skip_the_ownership_check_either(seeds, proxied):
    """PATCH rewrites a conversation, so a skipped check here is a write, not a read."""
    import gateway.backend as backend

    with pytest.raises(HTTPException) as exc:
        await backend.patch_conversation(
            _request(f"/backend-api/conversation/{PROBE_CONVERSATION}",
                     method="PATCH", authorization=f"Bearer {JWT_SHAPED}",
                     body=json.dumps({"title": "x"}).encode()),
            PROBE_CONVERSATION)

    assert exc.value.status_code == 404
    assert proxied == []


async def test_the_banned_path_table_is_not_skippable_by_request_shape(seeds, proxied):
    """Same shape, a banned path: without a cookie the JWT-shaped caller was exempt."""
    import gateway.backend as backend

    with pytest.raises(HTTPException) as exc:
        await backend.reverse_proxy(
            _request("/backend-api/accounts/deactivate", method="POST",
                     authorization=f"Bearer {JWT_SHAPED}"),
            "backend-api/accounts/deactivate")

    assert exc.value.status_code == 403
    assert exc.value.detail == "Forbidden"
    assert proxied == []


async def test_the_conversation_list_is_not_read_out_of_the_shared_account(seeds, proxied):
    """The list route leaked the whole shared account's conversations, not one id.

    Its bypass was ``resolve_seed_token`` + a token-shape test, i.e. the same
    shape the probes used, so it is pinned with the same shape.  The mirror's
    own answer for an unknown caller is an empty list -- what must not happen
    is the upstream list being handed back.
    """
    import gateway.backend as backend

    response = await backend.get_conversations(
        _request("/backend-api/conversations", authorization=f"Bearer {JWT_SHAPED}"))

    assert proxied == [], "the shared account's conversation list must not be listed"
    payload = json.loads(response.body.decode())
    assert payload["items"] == []
    assert payload["total"] == 0


# ---------------------------------------------------------------------------
# The capability the exemption exists for: API clients on the API surface.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("prefix", ["", API_PREFIX])
async def test_a_cookie_less_bearer_client_still_reaches_the_api_entry(
        proxied, monkeypatch, prefix):
    """``/{API_PREFIX}/v1/...`` keeps taking a cookie-less Bearer caller.

    The gate runs in the catch-all, which is what an unregistered API subpath
    falls through to; the explicitly registered API routes never reach it.
    """
    import gateway.backend as backend

    monkeypatch.setattr(backend, "api_prefix", prefix or None)
    path = f"{prefix}/v1/chat/completions" if prefix else "v1/chat/completions"

    await backend.reverse_proxy(
        _request(f"/{path}", method="POST", authorization=f"Bearer {JWT_SHAPED}"), path)

    assert proxied == [path], "the API entry must still be forwarded upstream"


def test_api_entry_paths_are_recognised_with_and_without_the_prefix(monkeypatch):
    import gateway.backend as backend

    monkeypatch.setattr(backend, "api_prefix", API_PREFIX)
    for path in ("v1", "/v1", "v1/models", "/v1/chat/completions",
                 f"{API_PREFIX}/v1", f"/{API_PREFIX}/v1/models"):
        assert backend.is_api_entry_path(path) is True, path

    # The version-looking segment must be the API version *of the API surface*:
    # a mirror path that merely contains "v1" is not an entry.
    for path in ("", "/", "backend-api/conversation/v1", "backend-alt/v1/x",
                 "backend-api/v1/models", "v1abc/models", "api/v1/models",
                 f"{API_PREFIX}/backend-api/conversation/x"):
        assert backend.is_api_entry_path(path) is False, path


@pytest.mark.parametrize("path, seed_cookie, token, expected", [
    # The closed hole: mirror surface, no cookie, JWT-shaped Authorization.
    ("backend-api/conversation/x", "", JWT_SHAPED, False),
    # The retained capability: API surface, same shape.
    ("v1/models", "", JWT_SHAPED, True),
    # A caller presenting a seed is a mirror user even on the API surface.
    ("v1/models", "seed-owner", JWT_SHAPED, False),
    # Neither half of the shape on its own is enough.
    ("backend-api/me", "", "probe-not-a-jwt", False),
    ("backend-api/me", "", "", False),
    # A prefixed mirror path is not an API entry.
    ("h71zniu0qh/backend-api/conversation/x", "", JWT_SHAPED, False),
])
def test_only_a_cookie_less_bearer_caller_on_the_api_surface_is_exempt(
        monkeypatch, path, seed_cookie, token, expected):
    import gateway.backend as backend

    monkeypatch.setattr(backend, "api_prefix", None)
    assert backend.direct_access_exempt(path, seed_cookie, token) is expected


# ---------------------------------------------------------------------------
# Normal mirror use is untouched.
# ---------------------------------------------------------------------------

async def test_the_owner_still_reaches_their_own_conversation(seeds, proxied):
    import gateway.backend as backend

    response = await backend.update_conversation(
        _request("/backend-api/conversation/conv-owned", cookies={"token": "seed-owner"}),
        "conv-owned")

    assert response.status_code == 200
    assert proxied == ["backend-api/conversation/conv-owned"]


async def test_another_seed_sharing_the_account_is_still_refused(seeds, proxied):
    import gateway.backend as backend

    with pytest.raises(HTTPException) as exc:
        await backend.update_conversation(
            _request("/backend-api/conversation/conv-owned", cookies={"token": "seed-other"}),
            "conv-owned")

    assert exc.value.status_code == 404
    assert proxied == []
