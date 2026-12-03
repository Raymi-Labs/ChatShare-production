"""Metadata and fake-Gate candy contracts; no real quota is consumed."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from mirror.candy import Protocol, Refused, send_once, solve
from mirror.observability import (
    CURRENT,
    Completion,
    Context,
    Middleware,
    Reporter,
    error_class,
    navigation_evidence,
    observe_open,
    safe,
    strip_internal,
)

from tests.conftest import as_seat


async def test_navigation_terminal_evidence_survives_batch_wire(monkeypatch):
    import curl_cffi.requests
    from httpx import ASGITransport, AsyncClient

    key = '01234567-89ab-cdef-0123-456789abcdef'
    ref = hashlib.sha256(key.encode()).hexdigest()[:24]
    sent = []

    class Session:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def post(self, url, *, json, headers):
            sent.extend(json['events'])
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr(curl_cffi.requests, 'AsyncSession', Session)
    # Both mirrors use the same site-controlled receiver contract.
    reporter = Reporter(SimpleNamespace(control_origin='http://localhost', control_key='synthetic',
                                        carpool_origin='http://localhost', carpool_key='synthetic'))

    async def app(scope, receive, send):
        await send({'type':'http.response.start', 'status':404, 'headers':[]})
        await send({'type':'http.response.body', 'body':b'not persisted'})

    async with AsyncClient(transport=ASGITransport(app=Middleware(app, reporter)),
                           base_url='https://mirror.test') as client:
        response = await client.get('/c/'+key.upper()+'?token=never-in-evidence')
    await reporter.flush()
    terminal, = [e for e in sent if e['event'] == 'http.response']
    assert terminal['status'] == 404
    assert terminal['request_id'] == response.headers['x-request-id']
    assert terminal['detail'].endswith('; route conversation_page; conversation_ref '+ref)
    assert key not in str(terminal).lower()
    assert 'never-in-evidence' not in str(terminal)
    assert navigation_evidence('/backend-alt/conversation/'+key, '').endswith('conversation_ref '+ref)


def test_work_quota_keeps_only_validated_numeric_fields(capsys):
    from mirror.observability import observe_work_quota
    token = CURRENT.set(Context(account='account-fixture', seat='pb-7'))
    try:
        observe_work_quota({'rate_limit': {
            'primary_window': {'used_percent': 100, 'reset_at': 1800020000,
                               'token':'SYNTHETIC_PRIVATE_FIELD'},
            'secondary_window': {'used_percent': True, 'reset_at': 1800020000}},
            'user_id':'SYNTHETIC_PRIVATE_FIELD'})
        observe_work_quota({'unexpected': [{'used_percent': 100}]})
        observe_work_quota({'rate_limit': {'primary_window': {'used_percent': float('nan'), 'reset_at': 1}}})
    finally:
        CURRENT.reset(token)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and 'SYNTHETIC_PRIVATE_FIELD' not in lines[0]
    row = json.loads(lines[0])
    assert (row['category'], row['event'], row['account_id'], row['seat']) == (
        'quota', 'work.quota_snapshot', 'account-fixture', 'pb-7')
    assert row['detail'] == 'primary used_percent=100 reset_at=1800020000'


@pytest.mark.parametrize(
    "args,expected",
    [
        ({"network": True}, "network_proxy"),
        ({"status": 401}, "auth_session"),
        ({"status": 403, "challenge": True}, "cf_challenge"),
        ({"status": 429}, "rate_limit"),
        ({"status": 500}, "upstream_5xx"),
        ({"timeout": True}, "timeout"),
    ],
)
def test_six_injected_classes(args, expected):
    assert error_class(**args) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Bearer synthetic",
        "Bea\nrer synthetic",
        "cookie%3Dsynthetic",
        "\\u0073k-synthetic",
        "seat=synthetic",
    ],
)
def test_metadata_redaction(text):
    assert safe(text) == "[redacted]"


def test_sse_completion_not_body_substring():
    parser = Completion()
    parser.feed(b'data: {"text":"[DONE]"}\n\n')
    assert not parser.done
    for chunk in [b"da", b"ta: [DO", b"NE]\n", b"\n"]:
        parser.feed(chunk)
    assert parser.done


def test_internal_headers_stripped():
    assert strip_internal(
        {"X-CS-Trace": "abcdef", "x-cS-hop": "2", "Accept": "text/event-stream"}
    ) == {"Accept": "text/event-stream"}


async def test_real_socket_send_trace_and_upstream_headers(proxy):
    # v2: the request number comes from a trusted caller (the edge). The legacy
    # 16-hex X-CS-Trace is derived from it, never chosen by the client.
    client, base, _, upstream = proxy
    request_id = "0123456789abcdef" * 2
    response = await client.post(
        base + "/backend-api/f/conversation",
        json={"messages": [], "parent_message_id": "root"},
        headers={**as_seat("seat-1"), "x-cs-edge-trusted": "1", "x-request-id": request_id, "x-cs-hop": "1"},
    )
    assert response.headers["x-cs-trace"] == request_id[:16]
    assert response.headers["x-request-id"] == request_id
    assert not any(
        k.lower() in ("x-cs-trace", "x-cs-hop", "x-request-id", "traceparent") for k in upstream.seen[-1].headers
    )


async def test_real_socket_work_quota_is_observed_without_an_extra_request(proxy, capsys):
    client, base, _, upstream = proxy
    path = '/backend-api/wham/usage'
    payload = {'rate_limit': {'primary_window': {'used_percent': 100, 'reset_at': 1800020000}},
               'unrelated': 'SYNTHETIC_NOT_LOGGED'}
    upstream.pages[path] = ('application/json', json.dumps(payload).encode())
    rid = 'fedcba9876543210' * 2
    response = await client.get(base + path, headers={'x-cs-edge-trusted':'1',
                                                      'x-request-id':rid,'x-cs-hop':'1'})
    assert response.status_code == 200
    assert response.json() == payload
    assert sum(seen.target == path for seen in upstream.seen) == 1
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{')]
    snapshots = [row for row in rows if row.get('event') == 'work.quota_snapshot']
    assert len(snapshots) == 1 and snapshots[0]['request_id'] == rid
    assert 'SYNTHETIC_NOT_LOGGED' not in json.dumps(snapshots)


class Reply:
    def __init__(self, status=200, payload=None, chunks=(), challenge=False):
        self.status = status
        self.payload = payload
        self.chunks = chunks
        self.closed = False
        self.challenge = challenge

    def header(self, name):
        return "challenge" if self.challenge and name == "cf-mitigated" else ""

    async def close(self):
        self.closed = True

    async def read(self):
        self.closed = True
        return json.dumps(self.payload).encode()

    async def stream(self):
        for chunk in self.chunks:
            yield chunk


class FakeGate:
    def __init__(self, replies):
        self.settings = SimpleNamespace(
            upstream_origin="http://upstream.fixture:9876", account_id="test"
        )
        self.replies = list(replies)
        self.calls = []

    async def access_token(self):
        return "synthetic"

    def outbound_headers(self, headers, method, origin, authorization=None):
        return headers

    async def open(self, **request):
        self.calls.append(request)
        return self.replies.pop(0)


def protocol():
    # Deliberately marked fixture model; never used as a production fallback.
    return Protocol(
        "fixture-only",
        lambda gate: {"fixture": True},
        lambda p, proof: {"fixture_proof": proof},
        lambda gate: [0] * 10,
        lambda f: {"fixture": "yes"},
    )


async def test_candy_full_fake_gate_new_conversation():
    data = {"message": {"author": {"role": "assistant"}, "content": {"parts": ["21"]}}}
    reply = Reply(
        chunks=[("data: " + json.dumps(data) + "\n\n").encode(), b"data: [DONE]\n\n"]
    )
    gate = FakeGate(
        [
            Reply(
                payload={
                    "proofofwork": {"required": True, "seed": "x", "difficulty": "ff"}
                }
            ),
            Reply(payload={}),
            reply,
        ]
    )
    assert await send_once(gate, protocol()) == "21" and reply.closed
    assert [r["url"] for r in gate.calls] == [
        "http://upstream.fixture:9876/backend-api/sentinel/chat-requirements/prepare",
        "http://upstream.fixture:9876/backend-api/sentinel/chat-requirements/finalize",
        "http://upstream.fixture:9876/backend-api/f/conversation",
    ]
    body = json.loads(gate.calls[-1]["body"])
    assert body["conversation_id"] is None and body["parent_message_id"]
    assert body["messages"][0]["author"]["role"] == "user"
    assert solve("x", "ff", [0] * 10).startswith("gAAAAAB")


@pytest.mark.parametrize(
    "status,challenge,reason",
    [
        (429, False, "rate_limit"),
        (403, True, "cf_challenge"),
        (401, False, "auth_session"),
    ],
)
async def test_candy_refusal_no_send(status, challenge, reason):
    gate = FakeGate([Reply(status, challenge=challenge)])
    with pytest.raises(Refused, match=reason):
        await send_once(gate, protocol())
    assert len(gate.calls) == 1


async def test_candy_interrupted_stream_not_success():
    gate = FakeGate(
        [
            Reply(payload={}),
            Reply(payload={}),
            Reply(chunks=[b'data: {"text":"21"}\n\n']),
        ]
    )
    with pytest.raises(Refused, match="stream_interrupted"):
        await send_once(gate, protocol())


async def test_observed_gate_timeout_metadata_only():
    class Gate:
        settings = SimpleNamespace(account_id="fixture")

        @observe_open
        async def open(self, **kwargs):
            raise TimeoutError("Bearer synthetic")

    reporter = Reporter(SimpleNamespace(control_key="", control_origin=""))
    token = CURRENT.set(Context(sink=reporter))
    try:
        with pytest.raises(TimeoutError):
            await Gate().open(
                method="GET",
                url="http://fixture/path?token=synthetic",
                headers={},
                body=b"private",
            )
    finally:
        CURRENT.reset(token)
    rows = [r for r, _ in reporter.queue]
    assert rows[0]["error_class"] == "timeout"
    assert "synthetic" not in json.dumps(rows) and "private" not in json.dumps(rows)


def test_sse_crlf_and_large_split_frames():
    parser = Completion()
    for chunk in [
        b'data: {"text":"21"}\r',
        b"\n\r\n",
        b"data:[DONE]\r",
        b"\n\r",
        b"\n",
    ]:
        parser.feed(chunk)
    assert parser.done


def test_probe_metadata_never_returns_identity_material():
    from mirror.observability import probe_metadata

    result = probe_metadata(
        '{"planType":"plus","token":"synthetic"}',
        SimpleNamespace(device_id="synthetic"),
        {"oai-did": "synthetic"},
    )
    assert result == {"plan_type": "plus", "device_match": True}
    assert "synthetic" not in json.dumps(result)


@pytest.mark.parametrize(
    "text,state,answer",
    [
        ("２１，２９", "healthy", "both"),
        ("二十一颗", "healthy", "21"),
        ("二十九", "degraded", "29"),
        ("二十一万", "unknown", "unknown"),
        ("21.5", "unknown", "unknown"),
        ("2,100", "unknown", "unknown"),
    ],
)
def test_candy_verdict_boundaries(text, state, answer):
    from mirror.candy import parse_verdict

    assert parse_verdict(text) == {"state": state, "answer": answer}


async def test_candy_unknown_retries_only_once_and_refusal_does_not_retry(monkeypatch):
    from mirror import candy

    calls = []

    async def unknown(*args):
        calls.append(1)
        return "42"

    monkeypatch.setattr(candy, "send_once", unknown)
    result = await candy.run_detection(None, None)
    assert result["state"] == "unknown" and len(calls) == 2
    calls.clear()

    async def refused(*args):
        calls.append(1)
        raise Refused("rate_limit")

    monkeypatch.setattr(candy, "send_once", refused)
    result = await candy.run_detection(None, None)
    assert result["state"] == "skipped" and len(calls) == 1


async def test_candy_timeout_is_metadata_only(monkeypatch):
    from mirror import candy

    async def timeout(*args):
        raise TimeoutError("Bearer synthetic")

    monkeypatch.setattr(candy, "send_once", timeout)
    result = await candy.run_detection(None, None)
    assert result["state"] == "error" and result["detail"] == "timeout"
    assert "synthetic" not in json.dumps(result)


@pytest.mark.parametrize(
    "status,challenge,exc,expected",
    [
        (0, False, OSError("synthetic proxy unavailable"), "network_proxy"),
        (401, False, None, "auth_session"),
        (403, True, None, "cf_challenge"),
        (429, False, None, "rate_limit"),
        (500, False, None, "upstream_5xx"),
        (0, False, TimeoutError("synthetic timeout"), "timeout"),
        (0, False, ValueError("synthetic parser error"), "internal"),
    ],
)
async def test_six_failures_through_gate_callback(status, challenge, exc, expected):
    class Gate:
        settings = SimpleNamespace(account_id="fixture")

        @observe_open
        async def open(self, **kwargs):
            if exc:
                raise exc
            return Reply(status=status, challenge=challenge)

    reporter = Reporter(SimpleNamespace(control_key="", control_origin=""))
    token = CURRENT.set(Context(sink=reporter))
    try:
        if exc:
            with pytest.raises(type(exc)):
                await Gate().open(
                    method="GET", url="http://fixture/probe", headers={}, body=b""
                )
        else:
            await Gate().open(
                method="GET", url="http://fixture/probe", headers={}, body=b""
            )
    finally:
        CURRENT.reset(token)
    rows = [row for row, span in reporter.queue if not span]
    assert rows and all(r["error_class"] == expected for r in rows)
    assert "synthetic" not in json.dumps(rows)

@pytest.mark.parametrize('ending', [b'data: [DONE]\n\n', b'data: {"type":"message_stream_complete"}\n\n'])
def test_stream_error_cannot_be_success_even_with_done(ending):
    parser = Completion()
    for chunk in [b'data: {"error":{"code":"rate_limit_exceeded","message":"private"}}\n\n', ending]:
        parser.feed(chunk)
    assert parser.done
    assert parser.failed
    assert parser.error == 'rate_limit'
    assert 'private' not in repr(vars(parser))


def test_stream_error_unknown_payload_is_not_logged():
    parser = Completion()
    parser.feed(b'data: {"type":"error","error":{"code":"private-token","message":"private"}}\n\n')
    assert parser.failed
    assert parser.error == 'unknown'
    assert 'private' not in repr(vars(parser))


def test_stream_assistant_text_does_not_count_as_error():
    parser = Completion()
    parser.feed(b'data: {"message":{"content":{"parts":["error rate_limit_exceeded"]}}}\n\n')
    assert not parser.failed


async def test_send_middleware_marks_protocol_error_with_done_failed():
    from mirror.observability import Middleware
    reporter = Reporter(SimpleNamespace(control_key='', control_origin=''))
    async def app(scope, receive, send):
        await send({'type':'http.response.start', 'status':200, 'headers':[]})
        await send({'type':'http.response.body', 'body':b'data: {"error":{"code":"rate_limit_exceeded","message":"private"}}\n\ndata: [DONE]\n\n'})
    async def receive():
        return {'type':'http.request','body':b''}
    async def send(message):
        pass
    await Middleware(app, reporter)({'type':'http','path':'/backend-api/f/conversation','method':'POST','headers':[]}, receive, send)
    rows = [row for row, span in reporter.queue if not span]
    result = next(row for row in rows if row['event'] in ('send.complete', 'send.fail'))
    assert result['event'] == 'send.fail'
    assert result['ok'] == 0
    assert result['error_class'] == 'rate_limit'
    assert 'private' not in json.dumps(rows)
