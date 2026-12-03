"""Logging v2 step 1 (public site): adopt a request number only from trusted callers."""
import re
from pathlib import Path

from carpool.observability import trusted_caller
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

RID = "0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f"


def test_trusted_caller_rules():
    assert trusted_caller({"x-cs-edge-trusted": "1"})
    assert trusted_caller({"x-carpool-key": "test-key"}, "test-key")
    assert not trusted_caller({"x-carpool-key": "nope"}, "test-key")
    assert not trusted_caller({"x-cs-edge-trusted": "yes"}, "test-key")
    assert not trusted_caller({}, "")


def test_site_copy_is_identical_to_mirror():
    root = Path(__file__).resolve().parents[2]
    assert (root / "carpool/carpool/tracecontext.py").read_bytes() == (root / "mirror/mirror/tracecontext.py").read_bytes()


async def _client(db):
    app = build(db, origin="https://public.test", mirror_origin="https://mirror.test", entry_key="test-key")
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://public.test")


async def test_browser_cannot_choose_number(db):
    async with await _client(db) as client:
        r = await client.get("/capacity", headers={"x-request-id": RID, "traceparent": f"00-{RID}-{'4'*16}-01"})
    assert r.headers["x-request-id"] != RID
    assert re.fullmatch(r"[0-9a-f]{32}", r.headers["x-request-id"])
    assert r.headers["x-cs-trace"] == r.headers["x-request-id"][:16]
    assert len(r.headers.get_list("x-request-id")) == 1


async def test_ingress_number_kept(db):
    async with await _client(db) as client:
        r = await client.get("/capacity", headers={"x-cs-edge-trusted": "1", "x-request-id": RID})
    assert r.headers["x-request-id"] == RID


async def test_internal_number_kept_and_error_body_matches(db):
    async with await _client(db) as client:
        ok = await client.post("/internal/entry/consume", json={"ticket": "x" * 43},
                               headers={"x-carpool-key": "test-key", "traceparent": f"00-{RID}-{'4'*16}-01"})
        assert ok.headers["x-request-id"] == RID
        denied = await client.post("/enter/plus", headers={"origin": "https://public.test", "x-cs-edge-trusted": "1", "x-request-id": RID})
    assert denied.headers["x-request-id"] == RID
    if denied.headers.get("content-type", "").startswith("application/json"):
        assert denied.json().get("request_id") in (None, RID)
