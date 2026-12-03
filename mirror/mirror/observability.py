"""Bounded metadata pipeline. No headers, bodies or exception messages are logged."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import sys
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from . import tracecontext

TRACE = re.compile(r"^[0-9a-f]{16}$")
SECRET = re.compile(
    r'sk-|bearer\s|__secure-next-auth|oai-did\s*=|seat\s*=|(?:token|cookie|password|session[_ -]?id|seat[_ -]?pass|prompt|answer|st|rt)["\s]*[:=]|eyJ[A-Za-z0-9_-]{12,}\.',
    re.I,
)


def safe(value, limit=300):
    raw = str(value)
    decoded = raw
    for _ in range(3):
        decoded = unquote(decoded)
        decoded = re.sub(
            r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), decoded
        ).replace('\\"', '"')
    return (
        "[redacted]"
        if SECRET.search(re.sub(r"[\x00-\x1f\x7f-\x9f]", "", decoded))
        else re.sub(r"[\x00-\x1f\x7f-\x9f]", "", raw)[:limit]
    )


def strip_internal(headers):
    return tracecontext.strip(headers)


def error_class(
    status=0, *, challenge=False, timeout=False, network=False, quota=False
):
    if quota:
        return "quota"
    if timeout:
        return "timeout"
    if network:
        return "network_proxy"
    if challenge:
        return "cf_challenge"
    if status == 429:
        return "rate_limit"
    if status in (401, 403):
        return "auth_session"
    if status >= 500:
        return "upstream_5xx"
    if status >= 400:
        return "invalid_request"
    return "unknown"


@dataclass
class Context:
    trace: str = field(default_factory=lambda: secrets.token_hex(8))
    request: str = ""
    # W3C span id of this hop; the parent is what a trusted caller sent.
    span: str = field(default_factory=tracecontext.new_span_id)
    parent_span: str = ""
    seq: int = 0
    sink: object = None
    account: str = ""
    seat: str = ""
    slot_id: str = ""
    origin_class: str = "unknown"
    host: str = ""
    route: str = ""
    method: str = ""
    upstream_status: int = 0
    stage: str = "request"
    reason: str = ""

    def next(self):
        self.seq += 1
        return self.seq


CURRENT = contextvars.ContextVar("mirror_trace", default=None)


def route_template(path):
    path = urlsplit(path).path.strip('/')
    # Never retain resource IDs, filenames, signatures or queries in denial logs.
    parts = path.split('/')
    known = {'backend-api','api','auth','session','v1','initialize','spaces','v2','ecosystem',
             'call_mcp','widget','url_safe','my','recent','deep_research_reports','conversations',
             'conversation','f','files','download','apps','icon','assets','static','c','sandbox',
             'upload_reservations','claim_and_finish','process_upload_stream',
             'image_safety_preview','__upload','wham','usage','init',
             # Route words measured on the file/library paths; keeping them
             # avoids a template of nothing but `{segment}`. Ported from public
             # mirror-mvp observability.py:105.
             'library','download_redirect','interpreter','executor','content','estuary'}
    return '/' + '/'.join(p if p in known else '{segment}' for p in parts if p)


def navigation_evidence(path, mode):
    """Keep route and truncated digest only; never record URL query or headers."""
    path = path.partition('?')[0]
    match = re.fullmatch(
        r'/(c|backend-(?:api|alt)/conversations?)/([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})',
        path)
    if match:
        family = 'conversation_page' if match[1] == 'c' else 'conversation_detail'
        ref = hashlib.sha256(match[2].lower().encode('ascii')).hexdigest()[:24]
        return f'; route {family}; conversation_ref {ref}'
    if path in ('/enter', '/seat', '/seat/enter'):
        return '; route entry'
    if path == '/' and mode == 'navigate':
        return '; route home_document'
    return ''


def routing(request, origin_class, path):
    ctx = CURRENT.get()
    if ctx:
        ctx.origin_class = origin_class
        host = request.headers.get('host','')
        ctx.host = host if re.fullmatch(r'[A-Za-z0-9.:-]{1,180}',host) else '[invalid]'
        ctx.route, ctx.method = route_template(path), getattr(request,'method','WS')


def upstream_status(status):
    ctx = CURRENT.get()
    if ctx:
        ctx.upstream_status = status


def observe_work_quota(payload):
    """Capture only numeric, account-level windows from a response already read."""
    if not isinstance(payload, dict) or not isinstance(payload.get('rate_limit'), dict):
        return
    limit = payload['rate_limit']
    for name in ('primary', 'secondary'):
        window = limit.get(name + '_window')
        if not isinstance(window, dict):
            continue
        used, reset = window.get('used_percent'), window.get('reset_at')
        if (type(used) not in (int, float) or not 0 <= used <= 100
                or type(reset) is not int or not 0 < reset < 10**12):
            continue
        emit('quota', 'work.quota_snapshot', status=200, method='GET',
             path='/backend-api/wham/usage',
             detail=f'{name} used_percent={int(used)} reset_at={reset}')


def decision(stage, reason, status):
    ctx = CURRENT.get()
    if ctx:
        ctx.stage, ctx.reason = stage, reason
        emit('boundary', 'request.denied' if status<500 else 'response.failed', ok=False,
             status=status, error=boundary_error(status, ctx), path=ctx.route, method=ctx.method,
             detail=f'phase {stage}; reason {reason}; origin {ctx.origin_class}; host {ctx.host}; upstream {ctx.upstream_status}; client {status}')


def boundary_error(status, ctx):
    # A local permission/seat/capacity refusal is not an upstream login failure.
    # Keep the two diagnoses separate without persisting arbitrary reason text.
    if ctx.stage == 'transport' and ctx.reason == 'upload_proxy_failed':
        return 'network_proxy'
    if ctx.reason and ctx.stage in ('policy', 'seat', 'capacity', 'origin', 'decode', 'request'):
        return ctx.stage
    return error_class(status)


def ws_ended(
    *,
    ended_by: str,
    upstream_code: int | None,
    downstream_code: int | None,
    client_code: int | None,
    duration_ms: int,
    idle_ms: int,
    dropped: int,
    client_idle_ms: int = 0,
    error: str = "",
) -> None:
    """One row per relayed realtime connection, saying which side ended it.

    The upstream close code is the fact a browser-side 1006 cannot supply: an
    idle reclaim, an upstream refusal and a client leaving all look the same
    downstream. The peer's close *reason* is deliberately never read — it is
    peer-controlled text and may carry secrets.
    """
    normal = (
        not error
        and (ended_by in ("client", "deadline")
             or (ended_by == "upstream" and upstream_code in (1000, 1001)))
    )
    emit(
        "ws",
        "ws.upstream_close",
        ok=normal,
        status=101,
        ms=duration_ms,
        error="" if normal else (error or "network_proxy"),
        detail=(
            f"ended_by {ended_by}; upstream_close {upstream_code}; "
            f"downstream_close {downstream_code}; client_close {client_code}; "
            f"idle_ms {idle_ms}; client_idle_ms {client_idle_ms}; dropped {dropped}"
        ),
        persist=False,
    )


def emit(
    category,
    name,
    *,
    ok=True,
    status=0,
    ms=0,
    error="",
    path="",
    method="",
    account_id="",
    detail="",
    raw="",
    persist=True,
):
    ctx = CURRENT.get()
    if ctx is None:
        return
    path = urlsplit(path).path
    path = re.sub(r"/[A-Za-z0-9_.=-]{48,}", "/[id]", path)
    row = {
        "at": int(time.time()),
        "trace_id": ctx.trace,
        "request_id": safe(ctx.request, 64),
        "source": "mirror",
        "category": category,
        "event": name,
        "ok": int(ok),
        "error_class": error,
        "error_raw": safe(raw or str(status), 120) if not ok else "",
        "duration_ms": ms,
        "status": status,
        "upstream_status": status if category == "upstream" else ctx.upstream_status,
        "origin_class": ctx.origin_class,
        "host": ctx.host,
        "route_template": ctx.route,
        "stage": ctx.stage,
        "reason": ctx.reason,
        "account_id": safe(account_id or ctx.account, 64),
        "seat": safe(ctx.seat, 64),
        "slot_id": safe(ctx.slot_id, 64),
        "path": safe(path, 240),
        "method": safe(method, 12),
        "seq": ctx.next(),
        "detail": safe(detail),
    }
    print(
        json.dumps(
            {"ts": row["at"], "trace": ctx.trace, "cat": category, "evt": name, **row},
            ensure_ascii=False,
        ),
        flush=True,
    )
    # Decisions remain stdout + trace spans; only client.complete contributes
    # a persisted terminal HTTP event. Otherwise one refusal counts twice.
    if ctx.sink and persist and not (category == 'boundary' and name in ('request.denied', 'response.failed')):
        ctx.sink.add(row)
    if not ok or ms >= 2000 or category in ("send", "health", "candy", "job"):
        span = {
            "at": row["at"],
            "trace_id": ctx.trace,
            "seq": ctx.next(),
            "hop": "upstream"
            if category == "upstream"
            else "stream"
            if category == "send"
            else "mirror",
            "phase": ctx.stage if category == "boundary" else "headers"
            if category == "upstream"
            else "stream"
            if category == "send"
            else "request",
            "status": status,
            "duration_ms": ms,
            "error_class": error,
            "error_raw": row["error_raw"],
            "detail": safe(detail),
        }
        if ctx.sink and persist:
            ctx.sink.add(span, span=True)


def observe_open(fn):
    @functools.wraps(fn)
    async def wrapped(self, *, method, url, headers, body, learn=True):
        start = time.monotonic()
        ctx = CURRENT.get()
        if ctx:
            ctx.account = getattr(self.settings, "account_id", "") or ctx.account
            ctx.slot_id = getattr(self.settings, "slot_id", "") or ctx.slot_id
        try:
            result = await fn(
                self,
                method=method,
                url=url,
                headers=strip_internal(headers),
                body=body,
                learn=learn,
            )
        except BaseException as exc:
            cancelled = isinstance(exc, asyncio.CancelledError)
            code = getattr(exc, "code", None)
            timeout = isinstance(exc, TimeoutError) or code == 28
            emit(
                "upstream",
                "upstream.response",
                ok=False,
                ms=int((time.monotonic() - start) * 1000),
                error="unknown"
                if cancelled
                else error_class(timeout=True)
                if timeout
                else "network_proxy"
                if isinstance(exc, OSError) or isinstance(code, int)
                else "internal",
                raw=f"curl:{code}" if isinstance(code, int) else type(exc).__name__,
                path=url,
                method=method,
            )
            raise
        challenge = result.header("cf-mitigated").lower() == "challenge"
        if ctx:
            ctx.stage, ctx.reason = 'upstream', 'upstream_response'
            ctx.upstream_status = result.status
        emit(
            "upstream",
            "upstream.response",
            ok=result.status < 400 and not challenge,
            status=result.status,
            ms=int((time.monotonic() - start) * 1000),
            error=error_class(result.status, challenge=challenge)
            if result.status >= 400 or challenge
            else "",
            path=url,
            method=method,
            detail=('reader recovery' if ctx and ctx.origin_class == 'recovery' else 'reader foreground'),
        )
        return result

    return wrapped


def stream_error_class(event):
    """Only classify protocol error fields; never retain arbitrary error text."""
    payload = event.get("error")
    code = payload.get("code") if isinstance(payload, dict) else event.get("code")
    classes = {
        "rate_limit_exceeded": "rate_limit", "rate_limit": "rate_limit",
        "too_many_requests": "rate_limit", "429": "rate_limit",
        "invalid_session": "auth_session", "session_expired": "auth_session",
        "unauthorized": "auth_session", "401": "auth_session",
        "server_error": "upstream_5xx", "internal_server_error": "upstream_5xx",
        "invalid_request_error": "invalid_request",
    }
    return classes.get(str(code), "unknown")


class Completion:
    """Parse complete SSE frames across LF/CRLF and arbitrary chunk boundaries."""

    def __init__(self):
        self.buffer = b""
        self.data = []
        self.done = False
        self.failed = False
        self.error = ""
        self.frame_size = 0

    def feed(self, chunk):
        self.buffer += chunk
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            line = line.rstrip(b"\r")
            if not line:
                data = b"\n".join(self.data)
                self.data = []
                self.frame_size = 0
                if data == b"[DONE]":
                    self.done = True
                elif data:
                    try:
                        value = json.loads(data)
                        if isinstance(value, dict):
                            if value.get("type") == "message_stream_complete":
                                self.done = True
                            if value.get("error") or value.get("type") == "error":
                                self.failed = True
                                self.error = stream_error_class(value)
                    except (ValueError, UnicodeError):
                        pass
            elif line.startswith(b"data:"):
                self.frame_size += len(line)
                if self.frame_size <= 1024 * 1024:
                    self.data.append(line[5:].lstrip())
        if len(self.buffer) > 1024 * 1024:
            self.buffer = b""
            self.data = []
            self.frame_size = 0


class Reporter:
    def __init__(self, settings):
        self.settings = settings
        self.queue = deque()
        self.dropped = 0
        self.failures = 0
        self._flush_lock = asyncio.Lock()
        # Unconfigured reporting remains an explicit disabled sink, useful for
        # local standalone mirrors. Configured production always uses disk.
        if settings.control_key and settings.control_origin and hasattr(settings, 'state_dir'):
            from pathlib import Path

            from .logbuffer import Buffer
            self.queue = Buffer(Path(settings.state_dir or 'state') / 'telemetry.buffer')

    def add(self, row, span=False):
        if len(self.queue) >= 10000:
            self.dropped += 1
            self._note('rejected')
            return False
        try:
            self.queue.append((row, span))
        except (OSError, sqlite3.Error, BufferError):
            self.dropped += 1
            self._note('rejected')
            print('{"evt":"log.rejected"}', file=sys.stderr)
            return False
        return True

    def _note(self, name, n=1):
        if hasattr(self.queue, 'note'):
            try:
                self.queue.note(name, n)
            except (OSError, sqlite3.Error):
                print('{"evt":"log.counter_unavailable"}', file=sys.stderr)

    def status(self):
        return (self.queue.status() if hasattr(self.queue, 'status') else
                dict(backlog=len(self.queue), failures=self.failures, rejected=self.dropped, durable=False))

    async def flush(self):
        async with self._flush_lock:
            await self._flush()

    async def _flush(self):
        if not self.queue:
            return
        durable = hasattr(self.queue, 'batch')
        batch = self.queue.batch() if durable else []
        chunk = [(r, s) for _, r, s in batch] if durable else list(self.queue)[:100]
        if not self.settings.control_key or not self.settings.control_origin:
            if durable:
                self.queue.ack([i for i, _, _ in batch])
            else:
                for _ in chunk:
                    self.queue.popleft()
            return
        def wire(row, span):
            row = dict(row)
            for key in ('origin_class', 'host', 'route_template', 'stage', 'reason'):
                row.pop(key, None)
            if not span and row.get('category') == 'boundary':
                row['category'], row['event'] = 'ingress', 'http.response'
            if row.get('error_class') not in ('', 'network_proxy', 'auth_session', 'cf_challenge', 'rate_limit', 'upstream_5xx', 'timeout', 'quota', 'invalid_request', 'internal', 'unknown',
                    'policy', 'seat', 'capacity', 'origin', 'decode', 'request'):
                row['error_class'] = 'unknown'
            if span and row.get('phase') not in ('connect', 'request', 'headers', 'body', 'stream', 'parse'):
                row['phase'] = 'request'
            return row
        payload = {
            "events": [wire(r, s) for r, s in chunk if not s],
            "spans": [wire(r, s) for r, s in chunk if s],
        }
        if durable:
            payload['event_ids'] = [i for i, _, s in batch if not s] + [i for i, _, s in batch if s]
            payload['producer_id'] = self.queue.producer_id
            payload['storage'] = self.queue.status()
        # Old carpool ignores the batch fields but can still consume one outcome.
        first = next((r for r, s in chunk if not s), {})
        payload.update(
            action=first.get("event", "http"),
            ok=bool(first.get("ok", 1)),
            request_id=first.get("request_id", ""),
            account_id=first.get("account_id", ""),
            seat=first.get("seat", ""),
            ms=first.get("duration_ms", 0),
        )
        from curl_cffi.requests import AsyncSession

        for _attempt, delay in enumerate((0, 1, 5, 15)):
            if delay:
                await asyncio.sleep(delay)
            try:
                async with AsyncSession(timeout=5, trust_env=False) as client:
                    r = await client.post(
                        self.settings.control_origin.rstrip("/") + "/internal/log",
                        json=payload,
                        headers={
                            "x-mirror-internal-key": self.settings.control_key,
                            "x-cs-trace": first.get("trace_id", ""),
                            "x-cs-hop": str(max(r.get("seq", 0) for r, _ in chunk)),
                        },
                    )
                if r.status_code == 200:
                    if durable:
                        # New receiver confirms the entire durable envelope.
                        if r.json().get('accepted') != len(chunk):
                            self.failures += 1
                            self._note('failures')
                            return
                        self.queue.ack([i for i, _, _ in batch])
                    else:
                        for _ in chunk:
                            self.queue.popleft()
                    return
                if r.status_code in (400, 413):
                    # Permanent schema/size rejection is visible and terminal;
                    # it must not pin the oldest batch ahead of valid traffic.
                    self.dropped += len(chunk)
                    self._note('rejected', len(chunk))
                    if durable:
                        self.queue.ack([i for i, _, _ in batch])
                    else:
                        for _ in chunk:
                            self.queue.popleft()
                    print('{"evt":"log.batch_rejected"}', file=sys.stderr)
                    return
            except Exception:
                pass
            finally:
                # curl_cffi session cleanup may suppress CancelledError while
                # awaiting its timeout checker. The caller's cancellation is
                # still pending: do not turn shutdown/flush timeout into a
                # successful return, another retry, or a live Reporter.loop.
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise asyncio.CancelledError
        self.failures += 1
        self._note('failures')
        print('{"evt":"log.batch_pending","n":' + str(len(chunk)) + "}", file=sys.stderr)

    async def loop(self):
        while True:
            await asyncio.sleep(0.2)
            await self.flush()


def _navigation(headers, scope):
    return scope.get("method") in ("GET", "HEAD") and (
        headers.get("sec-fetch-mode") == "navigate" or "text/html" in headers.get("accept", ""))


def internal_headers(key):
    """Headers for a call to control on behalf of the current request.

    Carries the request number when there is one; background work with no
    request (sync loops, startup) gets a fresh number per call, so its rows are
    still joinable among themselves.
    """
    ctx = CURRENT.get()
    request_id = ctx.request if ctx and tracecontext.REQUEST_ID.fullmatch(ctx.request or "") else tracecontext.new_request_id()
    # Two generations of the same call. The commercial control plane reads
    # `x-mirror-internal-key`; the public site reads `x-carpool-key`
    # (measured 2026-11-20: the public site answers 403 to the former). The
    # unified image serves both, so it sends both — each side ignores the
    # header it does not own, and sending one name would make the other side
    # look like an auth failure rather than a naming mismatch.
    return {"x-mirror-internal-key": key, "x-carpool-key": key,
            **tracecontext.outbound_headers(request_id)}


def trusted_caller(headers, internal_key):
    """Only the edge (it strips then sets X-CS-Edge-Trusted after verifying mTLS)
    or one of our own services (shared internal key) may hand us a request number.
    """
    if headers.get("x-cs-edge-trusted", "") == "1":
        return True
    given = headers.get("x-mirror-internal-key", "")
    return bool(internal_key and given and hmac.compare_digest(given, internal_key))


class Middleware:
    def __init__(self, app, reporter, internal_key=""):
        self.app = app
        self.reporter = reporter
        self.internal_key = internal_key

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]}
        trusted = trusted_caller(headers, self.internal_key)
        chosen = tracecontext.inbound(headers, trusted)
        ctx = Context(
            trace=tracecontext.legacy_trace(chosen.request_id),
            request=chosen.request_id,
            parent_span=chosen.parent_span,
            sink=self.reporter,
        )
        hop = headers.get("x-cs-hop", "0")
        if trusted and hop.isdigit() and len(hop) <= 7:
            ctx.seq = min(int(hop), 1000000)
        scope.setdefault("state", {}).update(request_id=ctx.request, trace_id=ctx.trace)
        token = CURRENT.set(ctx)
        start = time.monotonic()
        status = 500
        first = False
        complete = Completion()
        failed = ""
        failure_type = ""
        websocket = scope["type"] == "websocket"
        close_code = 0
        client_disconnected = False
        sending = scope.get("method") == "POST" and scope["path"] in (
            "/backend-api/f/conversation",
            "/backend-api/conversation",
        )
        if sending:
            emit("send", "send.start", path=scope["path"], method="POST")

        started = False

        async def wrapped(message):
            nonlocal status, first, close_code, started
            if message["type"] == "http.response.start":
                started = True
            if message['type']=='websocket.close':
                close_code = message.get('code', 1000)
                status = 101 if first else 403
            if message['type']=='websocket.accept':
                first, status = True, 101
            if message["type"] == "http.response.start":
                status = message["status"]
                h = list(message.get("headers", []))
                # The number is decided once, on the way in; an app response
                # header must not rename the request halfway through its logs.
                h = [(k, v) for k, v in h if k.lower() not in (b"x-cs-trace", b"x-request-id")]
                h.extend(tracecontext.response_headers(ctx.request))
                message = {**message, "headers": h}
            if (
                sending
                and message["type"] == "http.response.body"
                and message.get("body")
            ):
                if not first:
                    first = True
                    emit(
                        "send",
                        "send.first_byte",
                        status=status,
                        ms=int((time.monotonic() - start) * 1000),
                    )
                complete.feed(message["body"])
            await send(message)

        async def received():
            nonlocal close_code, client_disconnected
            message = await receive()
            if message['type'] == 'http.disconnect':
                client_disconnected = True
            if message['type'] == 'websocket.disconnect':
                close_code = message.get('code', 1005)
            return message

        try:
            await self.app(scope, received, wrapped)
        except asyncio.CancelledError:
            failed = "cancel"
            raise
        except Exception as exc:
            failed = "timeout" if isinstance(exc, TimeoutError) else "internal"
            failure_type = type(exc).__name__[:48]
            if not (scope["type"] == "http" and not started and _navigation(headers, scope)):
                raise
            # Logging v2: a person navigating gets a page with the number to
            # quote, not a bare "Internal Server Error". Only if nothing has been
            # sent yet; API/stream callers keep the original failure behaviour.
            from .errorpage import page
            body = page(500).encode()
            status = 500
            await send({"type": "http.response.start", "status": 500, "headers": [
                (b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store"),
                *tracecontext.response_headers(ctx.request)]})
            await send({"type": "http.response.body", "body": body})
        except BaseException as exc:
            failed = "timeout" if isinstance(exc, TimeoutError) else "internal"
            failure_type = type(exc).__name__[:48]
            raise
        finally:
            if sending:
                ok = not failed and not complete.failed and status < 400 and complete.done
                emit(
                    "send",
                    "send.complete"
                    if ok
                    else "send.cancel"
                    if failed == "cancel"
                    else "send.fail",
                    ok=ok,
                    status=status,
                    ms=int((time.monotonic() - start) * 1000),
                    error=""
                    if ok
                    else "unknown"
                    if failed == "cancel"
                    else failed or complete.error or error_class(status),
                    detail=("stream_error" if complete.failed else
                            "stream_completed" if ok else "stream_incomplete")
                        + (f'; exception {failure_type}' if failure_type else '')
                        + f'; downstream_disconnected {int(client_disconnected)}',
                )
            boundary_ok = not failed and status < 400
            if websocket:
                boundary_ok = boundary_ok and first and close_code in (1000, 1001)
            emit('ws' if websocket else 'boundary',
                ('ws.close' if first else 'ws.refuse') if websocket else 'client.complete',
                ok=boundary_ok, status=status, ms=int((time.monotonic() - start) * 1000),
                error='' if boundary_ok else failed or boundary_error(status, ctx), path=ctx.route or route_template(scope['path']),
                method=ctx.method or scope.get('method','WS'),
                detail=f'phase {ctx.stage}; reason {ctx.reason}; origin {ctx.origin_class}; host {ctx.host}; upstream {ctx.upstream_status}; client {status}'
                    + (f'; close {close_code}' if websocket else '')
                    + (f'; exception {failure_type}' if failure_type else '')
                    + navigation_evidence(scope['path'], headers.get('sec-fetch-mode','')))
            CURRENT.reset(token)


def install(app, pool):
    reporter = Reporter(pool.template)
    app.state.event_reporter = reporter
    pool._event_reporter = reporter
    app.add_middleware(Middleware, reporter=reporter, internal_key=pool.template.control_key)
    from .candy import register

    register(app, pool)
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with previous(application):
            task = asyncio.create_task(reporter.loop())
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                try:
                    await asyncio.wait_for(reporter.flush(), 2)
                except TimeoutError:
                    print('{"evt":"log.shutdown_timeout"}', file=sys.stderr)
                finally:
                    if hasattr(reporter.queue, 'close'):
                        reporter.queue.close()

    app.router.lifespan_context = lifespan


def probe_metadata(document, client, jar):
    """Extract only a plan enum and an equality bit; never return cookie values."""
    text = document.replace('\\"', '"')
    match = re.search(r'"planType"\s*:\s*"(free|plus|pro)"', text)
    expected = getattr(client, "device_id", "") if client else ""
    observed = jar.get("oai-did")
    return {
        "plan_type": match[1] if match else "",
        "device_match": bool(expected == observed) if expected and observed else None,
    }
