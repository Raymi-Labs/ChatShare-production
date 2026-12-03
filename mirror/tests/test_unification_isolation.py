"""N1–N8: the negative paths that keep two sites' seats apart.

Phase 2.7 of the pool unification. The eight negatives in
`docs/architecture/POOL_UNIFICATION_FINAL.md` §6 were prose until this module;
the 2026-11-19 incident is the reason they are now executable — every positive
path passed while the error path was never asserted.

**Where the site label is, and is not.** Tasks 2.1–2.6 of the unification (the
site tag, the allocation adapter, the unified state machine) are not implemented
in this tree yet. What *is* implemented, and what these tests pin, is the fence
that already protects the content: every conversation, file and research
relation is bound to `(account, seat)` when it is created, and any other seat is
refused. N1–N5 therefore use two seats as the two sites' representatives. When
the real site label lands, the shape of these tests does not change — only the
way `PUBLIC` and `COMMERCIAL` are derived does. N6 uses two accounts because the
pass already carries the account, which is the boundary a seat number cannot
see. N7 exercises the control-plane reservation idempotency that exists today.

**N8 is expected to fail, and that is the finding.** D0 implemented the 444 for
an unknown Host in nginx; the ASGI app itself still routes every host that is
not the public origin to the credential-free sandbox. The test asserts the
required app-level answer, so it will fail until the app agrees with the edge.
It is deliberately not skipped or weakened.
"""
from __future__ import annotations

import asyncio
import json
import socket
import sys
from dataclasses import replace
from pathlib import Path

import pytest_asyncio
import websockets
from mirror.accounts import Account, StaticAccounts
from mirror.app import create_app
from mirror.config import Settings
from mirror.pool import Pool

from mirror import seats
from tests.conftest import ACCOUNT, _serve, as_seat, pass_for
from tests.fake_upstream import ESTUARY_PNG
from tests.final_harness import Upstream, setup

# The two sites, represented by two seats until the site label exists. The names
# are deliberately not `seat-1`/`seat-2`: a reader should not mistake this for
# the ordinary two-passenger case.
PUBLIC = "p-public"
COMMERCIAL = "c-commercial"

# The control plane is a sibling package, not a dependency of the mirror app.
# It is put on the path only for N7, which is the one negative whose authority
# lives there.
CONTROL_PACKAGE = Path(__file__).resolve().parents[1] / "control"
if str(CONTROL_PACKAGE) not in sys.path:
    sys.path.insert(0, str(CONTROL_PACKAGE))


def _denied(response, what: str) -> None:
    """The one shape every seat-isolation refusal has."""
    assert response.status_code == 403, f"{what}: expected 403, got {response.status_code}"
    assert response.headers.get("x-chatshare-denied") == "1", \
        f"{what}: refused by something other than the seat fence"


# ---------------------------------------------------------------------------
# N1 / N2 — history is per seat, in both directions.
# ---------------------------------------------------------------------------

async def test_n1_public_seat_cannot_read_commercial_history(monkeypatch):
    # If this passed, a public visitor could open a paying customer's conversation
    # by its id and read the whole thread.
    conversation = "conv-commercial-n1"
    pool, client, calls, _ = setup(monkeypatch)
    try:
        book = pool.ledger(ACCOUNT)
        assert book.scoped(COMMERCIAL, "").claim(conversation, COMMERCIAL)

        before = len(calls)
        denied = await client.get(f"/backend-api/conversations/{conversation}",
                                  headers=as_seat(PUBLIC))
        _denied(denied, "public reading commercial history")
        assert len(calls) == before, "the refusal happened after the upstream call"

        # Positive control: the owner of the content can read it, so the 403
        # above is ownership and not a path the wall refuses for everybody.
        mine = await client.get(f"/backend-api/conversations/{conversation}",
                                headers=as_seat(COMMERCIAL))
        assert mine.status_code == 200
    finally:
        await client.aclose()
        await pool.aclose()


async def test_n2_commercial_seat_cannot_read_public_history(monkeypatch):
    # The symmetric leak: a paying customer reading a public session's history,
    # which would expose a visitor who never bought anything.
    conversation = "conv-public-n2"
    pool, client, calls, _ = setup(monkeypatch)
    try:
        book = pool.ledger(ACCOUNT)
        assert book.scoped(PUBLIC, "").claim(conversation, PUBLIC)

        before = len(calls)
        denied = await client.get(f"/backend-api/conversations/{conversation}",
                                  headers=as_seat(COMMERCIAL))
        _denied(denied, "commercial reading public history")
        assert len(calls) == before, "the refusal happened after the upstream call"

        mine = await client.get(f"/backend-api/conversations/{conversation}",
                                headers=as_seat(PUBLIC))
        assert mine.status_code == 200
    finally:
        await client.aclose()
        await pool.aclose()


# ---------------------------------------------------------------------------
# N3 — a file is content too, and it does not follow a conversation id.
# ---------------------------------------------------------------------------

async def test_n3_public_seat_cannot_fetch_commercial_file(monkeypatch):
    # If this passed, a public visitor holding a signed storage URL could fetch
    # the bytes a paying customer uploaded or generated.
    resource = "file-commercial-n3"
    pool, client, calls, replies = setup(monkeypatch)
    path = "/backend-api/estuary/content"
    replies[path] = Upstream(ESTUARY_PNG, "image/png")
    try:
        book = pool.ledger(ACCOUNT)
        assert book.scoped(COMMERCIAL, "").claim(resource, COMMERCIAL)
        query = f"?id={resource}&sig=synthetic&ts=123&fn=image.png&cid=opaque"

        before = len(calls)
        denied = await client.get(path + query, headers=as_seat(PUBLIC))
        _denied(denied, "public fetching a commercial file")
        assert len(calls) == before, "the refusal happened after the upstream call"

        mine = await client.get(path + query, headers=as_seat(COMMERCIAL))
        assert mine.status_code == 200
        assert mine.content == ESTUARY_PNG
    finally:
        await client.aclose()
        await pool.aclose()


# ---------------------------------------------------------------------------
# N4 — research control is account-scoped work, not a shared tool.
# ---------------------------------------------------------------------------

async def test_n4_public_seat_cannot_call_commercial_research_control(monkeypatch):
    # If this passed, a public visitor could drive or read another seat's deep
    # research session through `ecosystem/call_mcp` — including `export`.
    conversation = "conv-commercial-n4"
    tool = "tool-message-n4"
    session = "research-session-n4"
    pool, client, calls, replies = setup(monkeypatch)
    replies["/backend-api/ecosystem/call_mcp"] = Upstream(b'{"ok":true}')
    try:
        book = pool.ledger(ACCOUNT)
        assert book.scoped(COMMERCIAL, "").claim(conversation, COMMERCIAL)
        assert book.scoped(COMMERCIAL, "").record_research(
            COMMERCIAL, conversation, tool, session)

        body = {
            "app_uri": "connectors://connector_openai_deep_research",
            "method": "tools/call",
            "params": {"name": "get_state", "arguments": {"session_id": session}},
            "conversation_id": conversation,
            "message_id": tool,
        }
        before = len(calls)
        denied = await client.post("/backend-api/ecosystem/call_mcp",
                                   json=body, headers=as_seat(PUBLIC))
        _denied(denied, "public calling commercial research control")
        assert len(calls) == before, "the refusal happened after the upstream call"

        mine = await client.post("/backend-api/ecosystem/call_mcp",
                                 json=body, headers=as_seat(COMMERCIAL))
        assert mine.status_code == 200
    finally:
        await client.aclose()
        await pool.aclose()


# ---------------------------------------------------------------------------
# N5 — the realtime channel is shared; the frames are not.
# ---------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest_asyncio.fixture
async def ws_push_app(tmp_path):
    """A real socket and an upstream that pushes what the test tells it to.

    The production relay filters *downstream* frames; this fixture lets one
    frame be addressed to a conversation id or to a topic exactly the way the
    live pubsub does.
    """
    async def pushy(websocket):
        async for message in websocket:
            if isinstance(message, str) and message.startswith("emit "):
                await websocket.send(message[5:])
            else:
                await websocket.send(message)

    server = await websockets.serve(pushy, "127.0.0.1", 0)
    upstream_port = server.sockets[0].getsockname()[1]
    origin = f"http://127.0.0.1:{upstream_port}"
    port = _free_port()
    settings = Settings(
        upstream_origin=origin, proxy=None, cookies={},
        user_agent="template-UA", originator="chatgpt.com", access_token="",
        plan_type="plus", sandbox_origin=origin, state_dir=str(tmp_path),
        control_origin="http://carpool.invalid", control_key="test-key",
        public_origin=f"http://127.0.0.1:{port}")
    account = Account(
        account_id=ACCOUNT, plan="plus",
        cookies={"__Secure-next-auth.session-token": "synthetic"},
        user_agent="Account-UA", originator="chatgpt.com", access_token="",
        seats=3)
    pool = Pool(settings, StaticAccounts([account]))
    try:
        pool._sync = None  # Static transport fixture: no business authority.
        app = create_app(pool)
        app.state.event_reporter.settings = replace(settings, control_origin="")
        async with _serve(app, port=port) as (_base, port):
            yield port, pool
    finally:
        await pool.aclose()
        server.close()
        await server.wait_closed()


async def test_n5_commercial_seat_does_not_receive_public_session_frames(ws_push_app):
    # If this passed, a commercial seat could subscribe to a public session's
    # channel and watch that visitor's stream without ever owning it.
    port, pool = ws_push_app
    book = pool.ledger(ACCOUNT)
    assert book.scoped(PUBLIC, "").claim("conv-public-n5", PUBLIC)
    cookie = f"{seats.COOKIE}={pass_for(COMMERCIAL, secret='test-key')}"

    async with websockets.connect(
            f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
            origin=f"http://127.0.0.1:{port}",
            additional_headers={"Cookie": cookie}) as ws:
        # Baseline: a frame that names the public conversation by id is already
        # dropped, so the relay is alive and the failure below is not "no
        # channel".
        await ws.send('emit {"type":"event","payload":{"conversation_id":"conv-public-n5"}}')
        try:
            leaked = await asyncio.wait_for(ws.recv(), 0.6)
        except TimeoutError:
            leaked = None
        assert leaked is None, f"public conversation frame delivered: {leaked!r}"

        # The negative: the commercial seat asks for the public session's
        # channel by name, then an event arrives on that channel.
        await ws.send(json.dumps(
            {"id": 1, "command": {"type": "subscribe", "topic_id": "conv-public-n5"}}))
        echo = await asyncio.wait_for(ws.recv(), 2)
        assert json.loads(echo)["id"] == 1  # this connection's own command
        await ws.send('emit {"type":"event","topic_id":"conv-public-n5"}')
        try:
            leaked = await asyncio.wait_for(ws.recv(), 0.6)
        except TimeoutError:
            leaked = None
        assert leaked is None, (
            "commercial seat subscribed to a public session's channel and "
            f"received its frame: {leaked!r}")


# ---------------------------------------------------------------------------
# N6 — the pass carries the account; a seat number alone must not cross it.
# ---------------------------------------------------------------------------

async def test_n6_seat_a_pass_cannot_reach_seat_bs_conversation(monkeypatch, tmp_path):
    # If this passed, two accounts' identically-numbered seats would share one
    # history: the exact collision the account-in-the-pass exists to stop.
    pool, client, calls, _ = setup(monkeypatch, state_dir=str(tmp_path))
    # Both accounts deliberately use the same seat name. That is the real
    # collision: every account has a `seat-1`, and only the pass can say whose.
    acc_a = Account(account_id="acc-a", plan="plus",
                    cookies={"__Secure-next-auth.session-token": "cookie-a"},
                    user_agent="UA-A", originator="chatgpt.com", seats=3)
    acc_b = Account(account_id="acc-b", plan="plus",
                    cookies={"__Secure-next-auth.session-token": "cookie-b"},
                    user_agent="UA-B", originator="chatgpt.com", seats=3)
    pool.accounts = StaticAccounts([acc_a, acc_b])
    try:
        conversation = "conv-account-b-n6"
        assert pool.ledger("acc-b").scoped("seat-1", "").claim(conversation, "seat-1")

        before = len(calls)
        denied = await client.get(f"/backend-api/conversations/{conversation}",
                                  headers=as_seat("seat-1", account="acc-a"))
        _denied(denied, "account A's seat-1 reaching account B's conversation")
        assert len(calls) == before, "the refusal happened after the upstream call"

        mine = await client.get(f"/backend-api/conversations/{conversation}",
                                headers=as_seat("seat-1", account="acc-b"))
        assert mine.status_code == 200
    finally:
        await client.aclose()
        await pool.aclose()


# ---------------------------------------------------------------------------
# N7 — a replayed reservation request is one deduction, not two.
# ---------------------------------------------------------------------------

def _seed_control_db(db, now: int) -> None:
    """The minimum a reservable paid account needs: an observed slot, a route,
    a verified profile and credentials. Copied from the control-plane fixture
    shape because this module must stay runnable from `mirror/tests`."""
    from mirror_control import accounts
    from mirror_control import slot_observability as snapshots
    from mirror_control.identity import virtual_profile

    def seed(c):
        c.execute(
            "INSERT INTO egress(egress_id,url,state,created_at,exit_ip,timezone) "
            "VALUES ('test-egress','socks5h://proxy.test:1080','active',?,"
            "'192.0.2.1','UTC')", (now,))
        data = snapshots.normalize(
            {"id": "test-slot", "status": "running", "schedulable": True,
             "timezone": "UTC"},
            proxy={"exit_ip": "192.0.2.1", "timezone": "UTC"})
        snapshots.save_on(c, data, now, egress_id="test-egress",
                          tiers=["plus", "pro"], chrome_ready=True)
        accounts.add_on(c, "acc-1", tier="plus", purpose="paid", status="active",
                        egress_id="test-egress", at=now)
        accounts.put_credentials_on(c, "acc-1", session_token="synthetic-fixture")
        c.execute(
            "UPDATE accounts SET slot_id='test-slot', slot_state='ready', "
            "client_egress_id=egress_id, client_profile=? WHERE account_id='acc-1'",
            (virtual_profile("acc-1", "UTC").as_json(),))
    db.write_now(seed)


def test_n7_replayed_reservation_request_deducts_once(tmp_path):
    # If this passed with two, a retried checkout would sell the same seat twice
    # and the customer would pay for capacity that is already gone.
    from mirror_control import clock, commerce
    from mirror_control.db import Db

    now = 1793000000
    db = Db(tmp_path / "mirror.sqlite3")
    db.migrate()
    try:
        with clock.frozen(now):
            _seed_control_db(db, now)
            db.write_now(lambda c: commerce.enroll_on(c, "acc-1", now))
            first = db.write_now(lambda c: commerce.reserve_on(
                c, client_id="business", subject_ref="customer-n7", tier="plus",
                pool_policy="shared_5", duration_seconds=86400,
                request_key="reserve-replay-n7", at=now))
            replay = db.write_now(lambda c: commerce.reserve_on(
                c, client_id="business", subject_ref="customer-n7", tier="plus",
                pool_policy="shared_5", duration_seconds=86400,
                request_key="reserve-replay-n7", at=now))

            assert replay["reservation_id"] == first["reservation_id"]
            # The deduction count, not the response code: a replay must not
            # add a second hold even if it returns the first one.
            assert db.read_now(lambda c: commerce.occupied_on(c, "acc-1", now)) == 1
            assert db.read_now(lambda c: c.execute(
                "SELECT COUNT(*) FROM commerce_reservations").fetchone()[0]) == 1
            assert db.read_now(lambda c: c.execute(
                "SELECT COUNT(*) FROM commerce_requests "
                "WHERE kind='reserve' AND request_key='reserve-replay-n7'"
            ).fetchone()[0]) == 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# N8 — an unknown Host is not served at all.
# ---------------------------------------------------------------------------

async def test_n8_unknown_host_is_not_served(monkeypatch):
    # If this passed, a Host header nobody configured would still be routed —
    # in this app, to the credential-free sandbox path — and the 444 the edge
    # promises would be only an nginx accident.
    pool, client, _, _ = setup(monkeypatch)
    try:
        response = await client.get("/", headers={"host": "unknown.example.test"})
        assert response.status_code == 444, (
            "unknown Host was served as "
            f"{response.status_code}; the app must answer 444 like the edge")
    finally:
        await client.aclose()
        await pool.aclose()
