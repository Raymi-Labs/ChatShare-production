"""TC-001 first HTTP slice; synthetic upstream, never real credentials/network.

The tpp marker comes from official static JS (Solution Design §14). This slice
proves origin-based rejection and Chat controls, not a complete Work classifier.
Uncovered: old Work conversations, WS frame protocol, and handoff continuation
(no authoritative request fixture yet). Model flags use the §14 directory shape.
"""
import importlib
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from gateway import f_conversation_gateway as fcg
from gateway import backend
from utils import configs, globals, trials

rp = importlib.import_module("gateway.reverseProxy")

SEED = "tc001-synthetic-user"
ACCOUNT = "tc001-synthetic-account"
MODEL = "tc001-chat-model"
WORK_MODEL = "tc001-research-looking-model"
GENERATION_PATHS = (
    "/backend-api/conversation",
    "/backend-alt/conversation",
    "/backend-api/f/conversation",
    "/backend-alt/f/conversation",
)
PREPARE_PATHS = (
    "/backend-api/f/conversation/prepare",
    "/backend-alt/f/conversation/prepare",
)
ANSWER = {
    "message": {
        "author": {"role": "assistant"},
        "content": {"content_type": "text", "parts": ["tc001-local-answer"]},
        "status": "finished_successfully",
        "end_turn": True,
    }
}
STREAM = ("data: " + json.dumps(ANSWER) + "\n\ndata: [DONE]\n\n").encode()


class UpstreamResponse:
    def __init__(self, payload=None):
        self.status_code = 200
        self.cookies = {}
        self.headers = {"content-type": "text/event-stream" if payload is None else "application/json"}
        self.body = STREAM if payload is None else json.dumps(payload).encode()

    def json(self):
        return json.loads(self.body)

    async def aiter_content(self):
        yield self.body

    async def acontent(self):
        return self.body

    async def atext(self):
        return self.body.decode()


@pytest.fixture
def gateway(monkeypatch, db):
    """Keep production routing/admission/stream code; stub only upstream/auth.

    The parent conftest redirects cwd and both databases before app import. The
    transport substitute records every outgoing method/path/body and cannot open
    sockets. Catalog reads are allowed and return a known Chat model, so future
    classification does not need a test-only policy bypass.
    """
    upstream = []
    reservations = []

    class LocalClient:
        def __init__(self, *args, **kwargs):
            pass

        async def request(self, method, url, **kwargs):
            assert str(url).startswith("http://tc001-upstream.local/"), url
            path = httpx.URL(url).path
            raw = kwargs.get("data")
            body = json.loads(raw) if raw else kwargs.get("json", {})
            upstream.append((method.upper(), path, body))
            if method.upper() == "GET" and path.endswith("/models"):
                return UpstreamResponse({"models": [
                    {"slug": MODEL, "is_work_mode_model": False},
                    {"slug": WORK_MODEL, "is_work_mode_model": True},
                ]})
            if path.endswith("/prepare"):
                return UpstreamResponse({"conduit_token": "tc001-conduit"})
            if path.endswith("/sentinel/chat-requirements"):
                return UpstreamResponse({"token": "tc001-sentinel"})
            return UpstreamResponse()

        async def post_stream(self, url, **kwargs):
            return await self.request("POST", url, **kwargs)

        async def post(self, url, **kwargs):
            return await self.request("POST", url, **kwargs)

        async def get(self, url, **kwargs):
            return await self.request("GET", url, **kwargs)

        async def close(self):
            pass

        discard = close

    async def account(seed):
        return ACCOUNT

    async def access(token):
        return "tc001-synthetic-access"

    async def no_frontend(*args, **kwargs):
        return None

    async def frontend_context(*args, **kwargs):
        return {}, {}, {}, "tc001-synthetic-access"

    def reserve(seed):
        reservations.append(seed)
        return None

    monkeypatch.setattr(configs, "chatgpt_base_url_list", ["http://tc001-upstream.local"])
    monkeypatch.setattr(configs, "proxy_url_list", [])
    monkeypatch.setattr(configs, "sentinel_proxy_url_list", [])
    monkeypatch.setattr(configs, "enable_antiban", False)
    monkeypatch.setattr(configs, "enable_limit", False)
    monkeypatch.setattr(globals, "seed_map", {SEED: {"token": ACCOUNT, "conversations": []}})
    monkeypatch.setattr(trials, "reserve", reserve)
    monkeypatch.setattr(importlib.import_module("utils.Client"), "Client", LocalClient)
    for module in (rp, backend, fcg):
        monkeypatch.setattr(module, "Client", LocalClient)
        monkeypatch.setattr(module, "get_fp", lambda token: {})
        monkeypatch.setattr(module, "sentinel_proxy_url_list", [])
    monkeypatch.setattr(rp, "get_real_req_token", account)
    monkeypatch.setattr(rp, "verify_token", access)
    monkeypatch.setattr(rp, "refresh_cached_frontend", no_frontend)
    monkeypatch.setattr(backend, "get_real_req_token", account)
    monkeypatch.setattr(backend, "verify_token", access)
    monkeypatch.setattr(fcg, "get_real_req_token_wrapper", account)
    monkeypatch.setattr(fcg, "_upstream_context", frontend_context)
    monkeypatch.setitem(fcg._sentinel_cache, ACCOUNT, {
        "chat_token": "tc001-sentinel", "proof_token": "", "turnstile_token": "",
        "cached_at": time.time(),
    })

    # Copy the registered production handlers into an app without background
    # startup services or the disabled-gateway catch-all from tests/conftest.
    test_app = FastAPI()
    from app import app
    test_app.router.routes.extend(route for route in app.routes
                                  if route.endpoint.__module__ in {backend.__name__, fcg.__name__})
    return SimpleNamespace(app=test_app, upstream=upstream, reservations=reservations)


def body(origin):
    return {
        "action": "next", "model": MODEL, "conversation_origin": origin,
        "conversation_mode": {"kind": "primary_assistant"},
        "messages": [{"author": {"role": "user"},
                      "content": {"content_type": "text", "parts": ["hello"]}}],
    }


async def send(gateway, path, origin):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app),
                                 base_url="http://mirror.test", cookies={"token": SEED}) as client:
        return await client.post(path, json=body(origin) if isinstance(origin, str) else origin)


@pytest.mark.parametrize("path", GENERATION_PATHS + PREPARE_PATHS)
async def test_tc_001_tpp_rejected_before_execution_or_trial_reservation(gateway, path):
    response = await send(gateway, path, "tpp")
    execution = [call for call in gateway.upstream if call[0] != "GET"]
    observed = {"status": response.status_code, "upstream_writes": execution,
                "trial_reservations": gateway.reservations}
    assert response.status_code in (400, 403), observed
    assert not execution, observed
    assert not gateway.reservations, observed
    assert "work" in response.text.lower(), response.text


@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_tc_001_chat_primary_assistant_still_completes(gateway, path):
    response = await send(gateway, path, "chat")
    assert response.status_code == 200, response.text
    assert "tc001-local-answer" in response.text
    assert "[DONE]" in response.text
    generation = [call for call in gateway.upstream if call[0] == "POST"
                  and call[1].endswith("/conversation")]
    assert len(generation) == 1, gateway.upstream
    assert generation[0][2]["model"] == MODEL
    assert generation[0][2]["messages"][0]["content"] == body("chat")["messages"][0]["content"]
    assert generation[0][2]["messages"][0]["author"] == {"role": "user"}


@pytest.mark.parametrize("path", PREPARE_PATHS)
async def test_tc_001_chat_prepare_remains_available_without_trial_reservation(gateway, path):
    response = await send(gateway, path, "chat")
    assert response.status_code == 200, response.text
    assert response.json()["conduit_token"]
    assert not gateway.reservations


@pytest.mark.parametrize("path", GENERATION_PATHS)
@pytest.mark.parametrize("origin", [None, "chat"], ids=["deleted-origin", "forged-chat"])
async def test_tc_001_directory_work_model_cannot_bypass_using_origin(gateway, path, origin):
    payload = body("chat")
    payload["model"] = WORK_MODEL
    if origin is None:
        payload.pop("conversation_origin")
    response = await send(gateway, path, payload)
    execution = [call for call in gateway.upstream if call[0] != "GET"]
    observed = {"status": response.status_code, "upstream_writes": execution,
                "trial_reservations": gateway.reservations}
    assert response.status_code in (400, 403), observed
    assert not execution, observed
    assert not gateway.reservations, observed
    assert "work" in response.text.lower(), response.text


@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_tc_001_unknown_model_refreshed_then_only_this_generation_rejected(gateway, path):
    payload = body("chat")
    payload["model"] = "tc001-unknown-model"
    response = await send(gateway, path, payload)
    assert response.status_code in (400, 403, 422, 503), response.text
    assert "protocol_unsupported" in response.text, response.text
    assert any(method == "GET" and route.endswith("/models")
               for method, route, _ in gateway.upstream), gateway.upstream
    assert not [call for call in gateway.upstream if call[0] != "GET"]
    assert not gateway.reservations
    # A failed classification must not disable the account or known Chat model.
    known = await send(gateway, path, "chat")
    assert known.status_code == 200, known.text
    assert "tc001-local-answer" in known.text


@pytest.mark.parametrize('path', PREPARE_PATHS)
async def test_empty_official_speculative_prepare_is_local_and_does_not_admit(gateway, path):
    response = await send(gateway, path, {})
    assert response.status_code == 200
    assert response.json()['conduit_token']
    assert gateway.upstream == []
    assert not gateway.reservations
