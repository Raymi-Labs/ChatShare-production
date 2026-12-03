"""The front door from the carpool site.

This is the boundary the stand-in seat page never was: before it, anybody could
click any seat. Each property below is one of the reasons that was acceptable
for walking the isolation and is not acceptable for a product.

The carpool site is a stub here. That is deliberate — what is under test is this
side of the call: that the seat comes from the answer rather than from the
request, that a refusal is a refusal, and that an unreachable carpool does not
somehow produce a seat.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import time

import pytest
import pytest_asyncio
import uvicorn
from curl_cffi.requests import AsyncSession

from mirror import entry, seats
from mirror.app import create_app
from mirror.config import Settings
from mirror.upstream import Gate
from tests.conftest import ACCOUNT, _serve, make_pool, seat_of
from tests.fake_upstream import OUR_COOKIE, FakeUpstream

KEY = "test-carpool-key"


class StubCarpool:
    """A carpool site that answers exactly one question.

    It records the key it was given, because "did the mirror actually
    authenticate itself" is not visible from the mirror's side.
    """

    def __init__(self) -> None:
        self.seat_for: dict[str, str] = {}
        self.burned: set[str] = set()
        self.keys_seen: list[str] = []
        self.calls = 0
        # When every entitlement it vouches for ends. A day out unless a test
        # says otherwise; None answers with no usable end at all.
        self.ends_at: float | None = time.time() + 86400
        # Which upstream account the seat is on. Every answer carries it: a seat
        # number alone does not identify anybody, because every account has its
        # own seat-1.
        self.account_id: str = ACCOUNT

    async def app(self, scope, receive, send):
        assert scope["type"] == "http"
        if scope["path"] in ("/internal/conversations", "/internal/usage", "/internal/entry/validate"):
            raw = json.dumps({"owned": {}, "released": {}, "bindings": {}, "counters": [], "valid": True}).encode()
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": raw})
            return
        self.calls += 1
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        self.keys_seen.append(headers.get("x-mirror-internal-key", ""))

        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        ticket = json.loads(body or b"{}").get("ticket", "")

        if headers.get("x-mirror-internal-key") != KEY:
            status, payload = 403, {"error": "denied"}
        elif ticket in self.burned or ticket not in self.seat_for:
            status, payload = 400, {"error": "no"}
        else:
            self.burned.add(ticket)          # single use, like the real one
            status, payload = 200, {"user_id": "u_test",
                                    "account_id": self.account_id,
                                    "seat": self.seat_for[ticket],
                                    "ends_at": self.ends_at, "binding_id": "b-1", "grant_id": ticket}

        raw = json.dumps(payload).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": raw})


@pytest_asyncio.fixture
async def carpool():
    stub = StubCarpool()

    # A plain function, not the bound method: uvicorn sniffs the signature to
    # tell ASGI2 from ASGI3, and a bound method's `self` makes it guess wrong.
    async def asgi(scope, receive, send):
        await stub.app(scope, receive, send)

    async with _serve(asgi) as (base, _):
        stub.origin = base
        yield stub


@pytest_asyncio.fixture
async def mirror(carpool):
    """A mirror wired to the stub carpool, with the stand-in page off."""
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin,
        proxy=None,
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
        user_agent="MirrorTest/1.0",
        originator="chatgpt.com",
        access_token="test-token",
        plan_type="free",
        sandbox_origin=upstream.origin,
        control_origin=carpool.origin,
        control_key=KEY,
        seat_page=False,
    )
    gate = Gate(settings)
    async with _serve(create_app(make_pool(settings))) as (base, port):
        async with AsyncSession() as client:
            yield client, base, carpool
    await gate.aclose()
    await upstream.stop()


async def test_a_ticket_becomes_the_seat_the_carpool_named(mirror):
    """The seat comes back on a connection the browser is not part of."""
    client, base, carpool = mirror
    carpool.seat_for["tkt-good"] = "seat-2"

    landed = await client.get(f"{base}/{entry.PATH}?t=tkt-good",
                              allow_redirects=False)
    assert landed.status_code == 200
    assert seat_of(landed, KEY) == (ACCOUNT, "seat-2")
    # HttpOnly, unlike the stand-in's cookie: this is not a control the
    # passenger is meant to see or edit.
    assert "httponly" in landed.headers.get("set-cookie", "").lower()
    # And it must clear the app's cache before navigating, for the same reason
    # the stand-in page does: a stale sidebar is somebody else's titles.
    assert landed.text.index("localStorage.removeItem") < landed.text.index("location.replace")


async def test_the_browser_cannot_name_its_own_seat(mirror):
    """The whole point of the handoff. A ticket the carpool mapped to seat-2
    cannot be turned into seat-1 by anything the client sends."""
    client, base, carpool = mirror
    carpool.seat_for["tkt"] = "seat-2"

    landed = await client.get(
        f"{base}/{entry.PATH}?t=tkt&seat=seat-1",
        headers={"cookie": f"{seats.COOKIE}=seat-1", "x-seat": "seat-1"},
        allow_redirects=False)
    assert seat_of(landed, KEY) == (ACCOUNT, "seat-2")


async def test_a_used_ticket_does_not_work_twice(mirror):
    """Tickets travel in URLs: history, Referer, a link pasted into a group."""
    client, base, carpool = mirror
    carpool.seat_for["once"] = "seat-1"

    first = await client.get(f"{base}/{entry.PATH}?t=once", allow_redirects=False)
    assert first.status_code == 200
    again = await client.get(f"{base}/{entry.PATH}?t=once", allow_redirects=False)
    assert again.status_code == 400
    assert "set-cookie" not in {k.lower() for k in again.headers}


async def test_a_refusal_says_what_to_do_next(mirror):
    """A dead end is a support ticket. The way out is always the same."""
    client, base, _ = mirror
    refused = await client.get(f"{base}/{entry.PATH}?t=never-issued",
                               allow_redirects=False)
    assert refused.status_code == 400
    assert "重新点一次" in refused.text
    assert "回到 ChatShare" in refused.text


async def test_an_empty_ticket_never_reaches_the_carpool(mirror):
    """Cheap refusals happen here. Nothing stops a bot from hitting this path."""
    client, base, carpool = mirror
    before = carpool.calls
    refused = await client.get(f"{base}/{entry.PATH}", allow_redirects=False)
    assert refused.status_code == 400
    assert carpool.calls == before


async def test_the_mirror_authenticates_itself(mirror):
    """Without the key the redemption endpoint is open to anyone who can reach
    it. Checked from the carpool's side, because the mirror cannot see it."""
    client, base, carpool = mirror
    carpool.seat_for["k"] = "seat-1"
    await client.get(f"{base}/{entry.PATH}?t=k", allow_redirects=False)
    assert carpool.keys_seen[-1] == KEY


async def test_an_unreachable_carpool_does_not_hand_out_a_seat(mirror):
    """Failing open here would mean everyone lands on the owner seat and sees
    everything — the one outcome this feature exists to prevent."""
    client, base, carpool = mirror
    carpool.seat_for["t"] = "seat-1"
    # Point the mirror at a port with nothing on it.
    from mirror import app as mirror_app  # noqa: F401
    broken = await client.get(f"{base}/{entry.PATH}?t=t",
                              allow_redirects=False)
    assert broken.status_code == 200      # stub is up; this is the control

    # Now really break it: stop reading on the carpool side by pointing the
    # setting at a closed port, via a second mirror.
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin, proxy=None,
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
        user_agent="MirrorTest/1.0", originator="chatgpt.com",
        access_token="t", plan_type="free", sandbox_origin=upstream.origin,
        control_origin="http://127.0.0.1:1", control_key=KEY, seat_page=False,
    )
    gate = Gate(settings)
    async with _serve(create_app(make_pool(settings))) as (base2, _):
        async with AsyncSession() as client2:
            dead = await client2.get(f"{base2}/{entry.PATH}?t=anything",
                                     allow_redirects=False)
    await gate.aclose()
    await upstream.stop()
    assert dead.status_code == 400
    assert "set-cookie" not in {k.lower() for k in dead.headers}


async def test_the_stand_in_page_is_gone_in_production_shape(mirror):
    """It lets anybody click any seat. That is right for a local walk and wrong
    on a box the public can reach, so production turns it off."""
    client, base, _ = mirror
    from mirror import seatpage
    assert (await client.get(f"{base}/{seatpage.PATH}/")).status_code != 200
    assert (await client.get(f"{base}/{seatpage.SEATS_PATH}/seat-1",
                             allow_redirects=False)).status_code != 200


async def test_without_a_carpool_configured_the_door_is_not_there(proxy):
    """The default fixture has no carpool. A misconfigured deploy must fail
    closed — 404, not 'everybody is the owner'."""
    client, base, _, _ = proxy
    gone = await client.get(f"{base}/{entry.PATH}?t=x", allow_redirects=False)
    assert gone.status_code == 404


# ---------------------------------------------------------------- seat resale


async def test_selling_a_seat_forgets_the_previous_occupant(mirror, tmp_path):
    """A released seat keeps its conversations unless somebody says otherwise.

    Measured on the real deployment: three passengers walked the acceptance,
    their entitlements were cleared, the seats went back on sale — and the
    mirror's ledger still mapped two conversations to seat-2 and seat-3. The
    next buyer of seat-2 would have opened the chat and found a stranger's
    history, which is the one thing this whole feature exists to prevent.
    """
    client, base, carpool = mirror
    book = seats.SeatBook(str(tmp_path / "ledger.json"))
    book.claim("conv-a", "seat-2")
    book.claim("conv-b", "seat-2")
    book.claim("conv-c", "seat-3")

    assert book.evict("seat-2") == 2
    # seat-2's content is the owner's again — not deleted, just unclaimed.
    assert book.owner_of("conv-a") == seats.OWNER
    assert book.owns("conv-a", "seat-2") is False
    # The next buyer of seat-2 sees none of it.
    assert book.owns("conv-a", "seat-1") is False
    # And the neighbour is untouched.
    assert book.owner_of("conv-c") == "seat-3"


def test_eviction_survives_a_restart(tmp_path):
    """The ledger is a file. An eviction that only happened in memory would come
    back the next time the container restarts — and nothing would look wrong."""
    path = str(tmp_path / "ledger.json")
    book = seats.SeatBook(path)
    book.claim("conv-a", "seat-2")
    book.evict("seat-2")
    assert seats.SeatBook(path).owner_of("conv-a") == seats.OWNER


def test_the_owner_seat_cannot_be_evicted(tmp_path):
    """It is not a seat that gets sold, and 'everything unclaimed' is not a set
    this method could drop anyway."""
    book = seats.SeatBook(str(tmp_path / "ledger.json"))
    book.claim("conv-a", "seat-1")
    assert book.evict(seats.OWNER) == 0
    assert book.owner_of("conv-a") == "seat-1"


async def test_the_release_endpoint_needs_the_key(mirror):
    """Without it, anyone who can reach the mirror could hand a passenger's
    conversations back to the owner pool."""
    client, base, _ = mirror
    nokey = await client.post(f"{base}/{entry.RELEASE_PATH}",
                              json={"account_id": ACCOUNT, "seat": "seat-1", "binding_id": "b-1"},
                              allow_redirects=False)
    assert nokey.status_code == 403

    ok = await client.post(f"{base}/{entry.RELEASE_PATH}",
                           json={"account_id": ACCOUNT, "seat": "seat-1", "binding_id": "b-1"},
                           headers={"x-mirror-internal-key": KEY}, allow_redirects=False)
    assert ok.status_code == 200
    assert "evicted" in ok.json()


async def test_the_release_endpoint_is_not_a_get(mirror):
    """It changes state. A GET would be prefetchable and linkable."""
    client, base, _ = mirror
    got = await client.get(f"{base}/{entry.RELEASE_PATH}",
                           headers={"x-mirror-internal-key": KEY}, allow_redirects=False)
    assert got.status_code == 404
