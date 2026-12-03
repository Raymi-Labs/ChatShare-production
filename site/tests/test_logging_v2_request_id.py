"""Logging v2 step 1 (business site): one request number, edge-trusted only."""
import asyncio
import re
from pathlib import Path

import httpx

from chatshare_site import tracecontext as tc
from chatshare_site.adapters import MirrorClient
from chatshare_site.requestctx import set_request_id, reset
from test_business_edges import env  # noqa: F401  (fixture)

RID = "fedcba9876543210fedcba9876543210"


def test_site_copy_is_identical_to_mirror():
    root = Path(__file__).resolve().parents[2]
    assert (root / "site/chatshare_site/tracecontext.py").read_bytes() == (root / "mirror/mirror/tracecontext.py").read_bytes()


def test_browser_cannot_choose_request_number(env):  # noqa: F811
    c, _, _ = env
    r = c.get("/", headers={"x-request-id": RID, "traceparent": f"00-{RID}-{'3'*16}-01"})
    assert r.headers["x-request-id"] != RID
    assert re.fullmatch(r"[0-9a-f]{32}", r.headers["x-request-id"])
    assert r.headers["x-cs-trace"] == r.headers["x-request-id"][:16]


def test_edge_request_number_is_kept_on_pages_and_errors(env):  # noqa: F811
    c, _, _ = env
    trusted = {"x-cs-edge-trusted": "1", "traceparent": f"00-{RID}-{'3'*16}-01"}
    assert c.get("/", headers=trusted).headers["x-request-id"] == RID
    r = c.post("/api/orders", json={}, headers=trusted)  # CSRF rejection path
    assert r.status_code == 403 and r.headers["x-request-id"] == RID


def test_mirror_client_forwards_current_number():
    seen = {}

    def handler(request):
        seen.update({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(200, json={"available_seats": 1})

    class S:
        mirror_url = "https://control.test"
        mirror_client_id = "c"
        mirror_secret = "s" * 32

    client = MirrorClient(S())
    client.http = httpx.AsyncClient(base_url="https://control.test", transport=httpx.MockTransport(handler),
                                    headers=client.http.headers)

    async def run():
        token = set_request_id(RID)
        try:
            await client.capacity("plus", "shared_5")
        finally:
            reset(token)
            await client.close()

    asyncio.run(run())
    assert seen["x-request-id"] == RID
    assert seen["traceparent"].startswith(f"00-{RID}-")
    assert seen["x-cs-trace"] == RID[:16]
    assert seen["x-mirror-client"] == "c"


def test_mirror_client_without_request_mints_a_number():
    seen = {}

    def handler(request):
        seen["rid"] = request.headers["x-request-id"]
        return httpx.Response(200, json={})

    class S:
        mirror_url = "https://control.test"
        mirror_client_id = "c"
        mirror_secret = "s" * 32

    client = MirrorClient(S())
    client.http = httpx.AsyncClient(base_url="https://control.test", transport=httpx.MockTransport(handler))
    asyncio.run(client.get_grant("g"))
    assert tc.REQUEST_ID.fullmatch(seen["rid"])
