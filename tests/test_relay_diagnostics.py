"""Relay diagnostics: what a turn's stream actually did, and where it diverged.

The mirror's own log described the *upstream* stream and read as if it described
the one the browser got.  ``phase=stream_release ... events=3`` was counted on
frames read from upstream, so on 2026-09-14 a turn whose screen showed
``Error in message stream`` produced exactly the same line as a turn that
answered normally, and nothing in the mirror could tell them apart.

What these tests pin:

* the release line reports both sides -- frames and bytes read from upstream,
  frames and bytes handed to the browser, and how many frames were dropped;
* a stream upstream *hands off* is named as such, with the recovery channels it
  offered, instead of being reported as a completed turn;
* the terminal marker is reported together with the moment it was forwarded, so
  "ended" and "stopped" stop looking the same;
* the WebSocket relay reports whether its upstream connection was established
  and how much it actually delivered, which used to be invisible on success;
* the opt-in byte diff measures upstream bytes against forwarded bytes and
  withholds any context that looks like a credential.

The handoff is a *measurement*, not a hypothesis: reproduced 2026-09-14 against
the live upstream on a real Pro account by changing nothing but
``thinking_effort`` -- ``standard`` answers in one SSE of 21 frames, ``max`` ends
the SSE after three frames with ``stream_handoff`` followed by ``[DONE]``.
"""
import asyncio
import json
import time

import pytest
from starlette.requests import Request

from gateway import f_conversation_gateway as fcg
from gateway import ws_relay
from gateway.reverseProxy import StreamDiff, _relay_diffed

# ---------------------------------------------------------------------------
# The measured handoff stream, byte for byte as the live upstream sent it
# (conversation and turn ids replaced; they are not credentials)
# ---------------------------------------------------------------------------

HANDOFF = (b'data: {"type":"stream_handoff","conversation_id":"conv-1",'
           b'"turn_exchange_id":"tx-1","options":['
           b'{"type":"resume_sse_endpoint","topic_id":"conversation-turn-tx-1"},'
           b'{"type":"subscribe_ws_topic","topic_id":"conversation-turn-tx-1"}]}\n\n')
DONE = b"data: [DONE]\n\n"
DELTA_ENCODING = b'event: delta_encoding\ndata: "v1"\n\n'
STREAM_COMPLETE = b'data: {"type":"message_stream_complete","conversation_id":"conv-1"}\n\n'

# The flag upstream sets on a fully streamed turn too, which is why it is not
# what this module reports as a handoff.
STE_METADATA = (b'data: {"type":"server_ste_metadata","metadata":'
                b'{"turn_mode":"deep research","resume_with_websockets":true}}\n\n')

RESUME = b'data: {"type":"resume_conversation_token","v":"tok-1"}\n\n'
USER_ECHO = b'data: {"type":"message","message":{"author":{"role":"user"}}}\n\n'
SYSTEM_ECHO = b'data: {"type":"message","message":{"author":{"role":"system"}}}\n\n'


# ---------------------------------------------------------------------------
# Frame classification
# ---------------------------------------------------------------------------

def test_handoff_is_recognised_by_its_own_frame_type_only():
    """The metadata flag cannot stand in for the handoff frame.

    ``resume_with_websockets`` was measured ``true`` on a turn that streamed all
    21 of its frames over SSE, so reporting it as a handoff would mark healthy
    turns as handed off -- the exact confusion this is meant to remove.
    """
    assert fcg.handoff_of(HANDOFF) == "stream_handoff"
    assert fcg.handoff_of(STE_METADATA) == ""
    assert fcg.handoff_of(DONE) == ""
    assert fcg.handoff_of(b'data: {"type":"stream_handof"}\n\n') == ""


def test_handoff_options_name_the_channels_upstream_offered():
    assert fcg.handoff_options_of(HANDOFF) == "resume_sse_endpoint+subscribe_ws_topic"
    nothing = b'data: {"type":"stream_handoff","options":[]}\n\n'
    assert fcg.handoff_options_of(nothing) == "none"
    unnamed = b'data: {"type":"stream_handoff","options":[{"type":"future_channel"}]}\n\n'
    assert fcg.handoff_options_of(unnamed) == "other"
    assert fcg.handoff_options_of(DONE) == "-"


def test_terminal_markers_are_named_not_merely_presence():
    assert fcg.terminal_of(DONE) == "done"
    assert fcg.terminal_of(STREAM_COMPLETE) == "stream_complete"
    assert fcg.terminal_of(HANDOFF) == ""
    # A literal [DONE] inside a quoted message is not the transport's terminal.
    assert fcg.terminal_of(b'data: {"v":{"message":{"content":{"text":"[DONE]"}}}}\n\n') == ""


def test_a_handoff_is_counted_where_it_happened_and_the_terminal_where_it_left():
    facts = fcg.StreamFacts()
    for frame in (DELTA_ENCODING, HANDOFF, DONE):
        facts.observed(frame)
        facts.forwarded(frame, 1000)
    assert facts.handoff == "stream_handoff"
    assert facts.terminal == "done"
    assert facts.terminal_at_ms == 1000
    assert facts.upstream_frames == 3 and facts.forwarded_frames == 3
    assert facts.upstream_bytes == facts.forwarded_bytes == len(DELTA_ENCODING + HANDOFF + DONE)


def test_a_dropped_terminal_does_not_count_as_delivered():
    """The question the field answers is whether the *browser* was told."""
    facts = fcg.StreamFacts()
    facts.observed(DONE)
    facts.dropped()
    assert facts.terminal == "-" and facts.terminal_at_ms is None
    assert facts.dropped_frames == 1 and facts.forwarded_frames == 0
    assert facts.upstream_frames == 1


# ---------------------------------------------------------------------------
# The real route: its release line is the diagnosis
# ---------------------------------------------------------------------------

class _FakeUpstreamResponse:
    def __init__(self, events, status_code=200, delay=0.0):
        self._events = events
        self.status_code = status_code
        self._delay = delay
        self.headers = {"content-type": "text/event-stream; charset=utf-8"}

    async def aiter_content(self):
        for event in self._events:
            if self._delay:
                await asyncio.sleep(self._delay)
            yield event


class _FakeModelCatalog:
    status_code = 200

    def json(self):
        return {"models": [{"slug": "gpt-5-6-thinking", "is_work_mode_model": False}]}


class _FakeClient:
    def __init__(self, response):
        self._response = response
        self.closed = []

    async def get(self, url, **kwargs):
        # Keep real model classification; only its network dependency is fake.
        assert url == "https://upstream.test/backend-api/models"
        return _FakeModelCatalog()

    async def post_stream(self, *args, **kwargs):
        return self._response

    async def close(self):
        self.closed.append("closed")

    async def discard(self):
        self.closed.append("discarded")


BODY = {"model": "gpt-5-6-thinking", "conversation_mode": {"kind": "primary_assistant"},
        "messages": [{"author": {"role": "user"},
                      "content": {"content_type": "text", "parts": ["hi"]}}]}


def _request(body: dict):
    payload = json.dumps(body).encode("utf-8")
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await asyncio.Future()

    scope = {"type": "http", "http_version": "1.1", "method": "POST",
             "path": "/backend-api/f/conversation", "raw_path": b"/backend-api/f/conversation",
             "query_string": b"", "headers": [], "scheme": "http",
             "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
             "asgi": {"version": "3.0", "spec_version": "2.2"}}
    return Request(scope, receive)


async def _drive(events, monkeypatch, body=None, seed="s" * 45,
                 account="acct-test", access="access-token", delay=0.0):
    """Run the real ``f_conversation`` filter; return the bytes the client got.

    Everything the route goes to the network for is replaced -- account
    resolution, upstream context, the upstream hop itself -- but the streaming
    half under test (``content_generator`` -> legacy-echo filter -> research
    recorder -> ``with_heartbeat``) is the production one, and so is the log line
    this file asserts on.  The seed is 45 characters on purpose: that is the
    length ``content_generator`` treats as "do not record conversation
    ownership", which keeps these tests off the store.
    """
    body = BODY if body is None else body
    client = _FakeClient(_FakeUpstreamResponse(events, delay=delay))
    monkeypatch.setattr(fcg, "resolve_seed_token", lambda request: seed)
    monkeypatch.setattr(fcg, "enforce_tier", lambda token, model=None: None)
    monkeypatch.setattr(fcg, "pick_chatgpt_base_url", lambda: "https://upstream.test")

    async def _req_token(token):
        return account

    async def _context(request, req_token, host_url):
        return {}, {}, {}, access

    async def _admit(request, req_token, token):
        return None

    monkeypatch.setattr(fcg, "get_real_req_token_wrapper", _req_token)
    monkeypatch.setattr(fcg, "_upstream_context", _context)
    monkeypatch.setattr(fcg, "admit_generation", _admit)
    monkeypatch.setattr(fcg, "Client", lambda **kwargs: client)
    monkeypatch.setitem(fcg._sentinel_cache, account,
                        {"chat_token": "t", "proof_token": "p",
                         "turnstile_token": "u", "cached_at": time.time()})

    response = await fcg.f_conversation(_request(body))
    delivered = []

    async def send(message):
        if message["type"] == "http.response.body":
            delivered.append(message.get("body") or b"")

    async def receive():
        await asyncio.Event().wait()

    await response({"type": "http"}, receive, send)
    return b"".join(delivered)


def _lines(caplog, marker):
    return [r.getMessage() for r in caplog.records if marker in r.getMessage()]


def test_the_release_line_reports_both_sides_of_a_handed_off_turn(monkeypatch, caplog):
    """The line that used to read ``outcome=complete`` for a screen full of error."""
    with caplog.at_level("INFO"):
        delivered = asyncio.run(_drive([DELTA_ENCODING, HANDOFF, DONE], monkeypatch))
    assert delivered == DELTA_ENCODING + HANDOFF + DONE, "the handoff frame was not forwarded"
    release = _lines(caplog, "phase=stream_release")
    assert len(release) == 1, release
    line = release[0]
    for field in ("forwarded_frames=3",
                  f"forwarded_bytes={len(delivered)}",
                  f"upstream_bytes={len(delivered)}",
                  "upstream_frames=3",
                  "dropped_frames=0",
                  "handoff=stream_handoff",
                  "handoff_options=resume_sse_endpoint+subscribe_ws_topic",
                  "terminal=done",
                  "heartbeats=0"):
        assert field in line, f"{field!r} missing from {line!r}"
    assert "terminal_at_ms=-" not in line, "a forwarded terminal must carry its moment"


def test_legacy_echoes_are_counted_upstream_but_never_forwarded(monkeypatch, caplog):
    """Upstream frames and forwarded frames are different numbers.

    Reporting one as the other is how a dropped frame used to be invisible.
    """
    with caplog.at_level("INFO"):
        delivered = asyncio.run(
            _drive([RESUME, USER_ECHO, SYSTEM_ECHO, DELTA_ENCODING, DONE], monkeypatch))
    assert b"resume_conversation_token" not in delivered
    assert b'"role":"user"' not in delivered
    line = _lines(caplog, "phase=stream_release")[0]
    assert "upstream_frames=5" in line
    assert "forwarded_frames=2" in line
    assert "dropped_frames=3" in line
    assert f"forwarded_bytes={len(delivered)}" in line


def test_a_handed_off_research_turn_is_recorded_as_handed_off(monkeypatch, caplog):
    """An empty report on a handed-off turn is not "nothing was generated".

    The research record used to say ``state=complete ... report_chars=0`` with no
    way to tell the two apart, which is the shape that hid this from the panel.
    """
    body = dict(BODY, system_hints=["plugin:connector_openai_deep_research"])
    with caplog.at_level("INFO"):
        asyncio.run(_drive([DELTA_ENCODING, HANDOFF, DONE], monkeypatch, body=body))
    progress = _lines(caplog, "phase=research_progress")
    assert len(progress) == 1, progress
    assert "handoff=yes" in progress[0]
    assert "report_chars=0" in progress[0]


def test_a_keep_alive_comment_is_counted_apart_from_the_events(monkeypatch, caplog):
    """A comment frame is not an event.

    Counting the two together would make "the browser got N events" wrong
    exactly when the heartbeat is what kept the stream alive.
    """
    monkeypatch.setenv("RESEARCH_PROGRESS_HEARTBEAT_SECONDS", "0.01")
    with caplog.at_level("INFO"):
        delivered = asyncio.run(
            _drive([DELTA_ENCODING, DONE], monkeypatch, delay=0.05))
    assert delivered.count(b": keep-alive") > 0, "the heartbeat was never inserted"
    line = _lines(caplog, "phase=stream_release")[0]
    assert "forwarded_frames=2" in line, "comment frames must not inflate the event count"
    assert f"forwarded_bytes={len(DELTA_ENCODING + DONE)}" in line


def test_no_log_line_carries_a_credential(monkeypatch, caplog):
    """The hard constraint: the diagnosis may not become the leak."""
    with caplog.at_level("INFO"):
        asyncio.run(_drive([HANDOFF, DONE], monkeypatch,
                           seed="seed-SECRET-VALUE", account="acct-SECRET-VALUE",
                           access="access-SECRET-VALUE"))
    blob = "\n".join(r.getMessage() for r in caplog.records)
    assert blob, "the route produced no log output at all"
    assert "phase=stream_release" in blob
    for secret in ("seed-SECRET-VALUE", "acct-SECRET-VALUE", "access-SECRET-VALUE"):
        assert secret not in blob, f"{secret!r} reached the log"


# ---------------------------------------------------------------------------
# The opt-in byte diff
# ---------------------------------------------------------------------------

def test_the_diff_is_off_unless_the_operator_asks(monkeypatch):
    monkeypatch.delenv("RELAY_DIFF", raising=False)
    diff = StreamDiff()
    diff.upstream(DELTA_ENCODING)
    diff.forwarded(DELTA_ENCODING)
    assert diff.fields() is None, "the diff must cost nothing when it is not enabled"


def test_the_diff_reports_identical_when_nothing_was_changed(monkeypatch):
    monkeypatch.setenv("RELAY_DIFF", "1")
    diff = StreamDiff()
    for frame in (DELTA_ENCODING, HANDOFF, DONE):
        diff.upstream(frame)
        diff.forwarded(frame)
    fields = diff.fields()
    assert "identical=true" in fields
    assert "first_diff_at=-" in fields
    assert f"upstream_bytes={len(DELTA_ENCODING + HANDOFF + DONE)}" in fields
    assert "captured=full" in fields


def test_the_diff_reports_where_a_rewrite_first_diverged(monkeypatch):
    """The offset is the actionable half: it says which byte was touched."""
    monkeypatch.setenv("RELAY_DIFF", "1")
    diff = StreamDiff()
    diff.upstream(b"https://chatgpt.com/backend-api/x")
    diff.forwarded(b"https://mirror.test/backend-api/x")
    fields = diff.fields()
    assert "identical=false" in fields
    assert "first_diff_at=8" in fields
    assert "chatgpt.com" in fields and "mirror.test" in fields


def test_the_diff_withholds_context_that_looks_like_a_credential(monkeypatch):
    monkeypatch.setenv("RELAY_DIFF", "1")
    secret = b"sess-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    diff = StreamDiff()
    diff.upstream(b"a" + secret)
    diff.forwarded(b"b" + secret)
    fields = diff.fields()
    assert "identical=false" in fields
    assert "ABCDEFGHIJKLMNOP" not in fields
    assert fields.count("<withheld>") == 2


def test_a_truncated_capture_is_reported_rather_than_silently_short(monkeypatch):
    monkeypatch.setenv("RELAY_DIFF", "1")
    monkeypatch.setattr("gateway.reverseProxy.RELAY_DIFF_MAX_BYTES", 8)
    diff = StreamDiff()
    diff.upstream(b"0123456789abcdef")
    diff.forwarded(b"0123456789abcdef")
    assert "captured=truncated" in diff.fields()


def test_the_conversation_diff_wrapper_forwards_every_byte_unchanged(monkeypatch, caplog):
    """A measurement must not change what it measures."""
    monkeypatch.setenv("RELAY_DIFF", "1")

    async def events():
        for frame in (DELTA_ENCODING, HANDOFF, DONE):
            yield frame

    async def run():
        return [chunk async for chunk in _relay_diffed(events(), "backend-api/conversation")]

    with caplog.at_level("INFO"):
        chunks = asyncio.run(run())
    assert b"".join(chunks) == DELTA_ENCODING + HANDOFF + DONE
    line = _lines(caplog, "phase=relay_diff")[0]
    assert "path=backend-api/conversation" in line
    assert "identical=true" in line


# ---------------------------------------------------------------------------
# The WebSocket relay: connected and delivered, not merely "up"
# ---------------------------------------------------------------------------

class _FakeUpstreamSocket:
    def __init__(self, frames):
        self._frames = list(frames)
        self.sent = []

    async def recv(self, timeout=None):
        if self._frames:
            return self._frames.pop(0), False
        raise ws_relay.WebSocketDisconnect(code=1000)

    async def send_str(self, text):
        self.sent.append(text)

    async def send_bytes(self, data):
        self.sent.append(data)


class _FakeConnect:
    def __init__(self, socket, error=None):
        self._socket, self._error = socket, error

    async def __aenter__(self):
        if self._error is not None:
            raise self._error
        return self._socket

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, connect):
        self._connect = connect

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def ws_connect(self, url, **kwargs):
        return self._connect


def _install_relay(monkeypatch, connect):
    monkeypatch.setattr(ws_relay, "AsyncSession", lambda **kwargs: _FakeSession(connect))
    monkeypatch.setattr(ws_relay, "_upstream_ws_base", lambda: "wss://upstream.test")

    async def _egress(seed):
        return "acct-test", None, "safari15_3"

    monkeypatch.setattr(ws_relay, "_account_egress", _egress)


def _connect_relay():
    from starlette.testclient import TestClient
    from app import app
    return TestClient(app).websocket_connect(
        "/backend-api/celsius/ws-relay/p0/ws/user/u-1?verify=secret-token",
        headers={"cookie": "token=seed-1"})


def test_the_relay_reports_a_connected_upstream_and_what_it_delivered(monkeypatch, caplog):
    """A relay that connects and delivers nothing is the state a handed-off
    turn dies in, and it looked exactly like one that answered."""
    upstream = _FakeUpstreamSocket([b'{"replied":true}', b"stream-item-1"])
    _install_relay(monkeypatch, _FakeConnect(upstream))
    with caplog.at_level("INFO"):
        with _connect_relay() as socket:
            socket.send_text('[{"id":1,"command":{"type":"subscribe","topic_id":"synthetic-topic"}}]')
            time.sleep(0.2)
        time.sleep(0.3)

    blob = "\n".join(r.getMessage() for r in caplog.records)
    assert "phase=connected" in blob, blob
    closed = _lines(caplog, "phase=closed")
    assert closed, blob
    assert "upstream=connected" in closed[0]
    assert "to_client_frames=2" in closed[0]
    assert "to_upstream_frames=1" in closed[0]
    assert "secret-token" not in blob, "the socket URL carries a credential"


def test_the_relay_reports_an_upstream_it_could_not_reach(monkeypatch, caplog):
    _install_relay(monkeypatch, _FakeConnect(None, error=ConnectionError("refused")))
    with caplog.at_level("INFO"):
        with _connect_relay():
            time.sleep(0.2)
        time.sleep(0.3)

    blob = "\n".join(r.getMessage() for r in caplog.records)
    closed = _lines(caplog, "phase=closed")
    assert closed, "a socket that never reached upstream must still report"
    assert "upstream=failed" in closed[0]
    assert "to_client_frames=0" in closed[0]
    assert "secret-token" not in blob
