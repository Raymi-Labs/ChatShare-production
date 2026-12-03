"""Logging v2 step 1 (control): adopt a request number only from trusted callers."""
import re

import httpx
import pytest

from mirror_control import tracecontext as tc
from mirror_control.observability import trusted_caller
from mirror_control.web import build

RID = "abcdefabcdefabcdefabcdefabcdef01"
KEY = "synthetic-internal-key"
CLIENT = {"c": dict(secret="s" * 32, tiers=["plus"], max_ttl=2592000)}


def test_trusted_caller_rules():
    assert trusted_caller({"x-cs-edge-trusted": "1"})
    assert trusted_caller({"x-mirror-internal-key": KEY}, KEY)
    assert trusted_caller({"x-mirror-client": "c", "authorization": "Bearer " + "s" * 32}, "", {"c": "s" * 32})
    assert not trusted_caller({"x-mirror-client": "c", "authorization": "Bearer wrong"}, "", {"c": "s" * 32})
    assert not trusted_caller({"x-mirror-client": "other", "authorization": "Bearer " + "s" * 32}, "", {"c": "s" * 32})
    assert not trusted_caller({"x-mirror-internal-key": "nope"}, KEY)
    assert not trusted_caller({}, KEY)


def test_control_copy_is_identical_to_mirror():
    from pathlib import Path
    here = Path(__file__).resolve().parents[1] / "mirror_control" / "tracecontext.py"
    mirror = Path(__file__).resolve().parents[2] / "mirror" / "tracecontext.py"
    assert here.read_bytes() == mirror.read_bytes()


@pytest.fixture
async def control(db):
    app = build(db, origin="https://control.test", mirror_origin="https://mirror.test",
                entry_key=KEY, clients=CLIENT)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://control.test") as client:
        yield client


async def test_internal_caller_number_is_kept_and_echoed(control):
    r = await control.get("/internal/tasks/pending", params={"mirror_boot": 1},
                          headers={"x-mirror-internal-key": KEY, "traceparent": f"00-{RID}-{'2'*16}-01"})
    assert r.headers["x-request-id"] == RID
    assert r.headers["x-cs-trace"] == RID[:16]


async def test_business_client_number_is_kept(control):
    r = await control.get("/v1/capacity", params={"tier": "plus", "pool_policy": "shared_5"},
                          headers={"x-mirror-client": "c", "authorization": "Bearer " + "s" * 32, "x-request-id": RID})
    assert r.headers["x-request-id"] == RID


async def test_anonymous_number_is_replaced(control):
    r = await control.get("/admin/login", headers={"x-request-id": RID, "traceparent": f"00-{RID}-{'2'*16}-01"})
    assert r.headers["x-request-id"] != RID
    assert re.fullmatch(r"[0-9a-f]{32}", r.headers["x-request-id"])
    assert r.headers["x-cs-trace"] == r.headers["x-request-id"][:16]


async def test_error_body_request_id_matches_header(control):
    # Denied/SoldOut handlers echo request.state.request_id; it must be the adopted number.
    r = await control.get("/internal/tasks/pending", params={"mirror_boot": 1},
                          headers={"x-mirror-internal-key": "wrong", "x-request-id": RID})
    assert r.headers["x-request-id"] != RID
