"""Bounded metadata pipeline. No headers, bodies or exception messages are logged."""

from __future__ import annotations
import asyncio
import contextvars
import functools
import json
import re
import secrets
import sqlite3
import sys
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit, unquote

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
    return {
        k: v for k, v in headers.items() if k.lower() not in ("x-cs-trace", "x-cs-hop")
    }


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
    seq: int = 0
    sink: object = None
    account: str = ""
    seat: str = ""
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
             'image_safety_preview','__upload'}
    return '/' + '/'.join(p if p in known else '{segment}' for p in parts if p)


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


def decision(stage, reason, status):
    ctx = CURRENT.get()
    if ctx:
        ctx.stage, ctx.reason = stage, reason
        emit('boundary', 'request.denied' if status<500 else 'response.failed', ok=False,
             status=status, error=stage, path=ctx.route, method=ctx.method,
             detail=f'phase {stage}; reason {reason}; origin {ctx.origin_class}; host {ctx.host}; upstream {ctx.upstream_status}; client {status}')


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
    if ctx.sink:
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
        if ctx.sink:
            ctx.sink.add(span, span=True)


def observe_open(fn):
    @functools.wraps(fn)
    async def wrapped(self, *, method, url, headers, body, learn=True):
        start = time.monotonic()
        ctx = CURRENT.get()
        if ctx:
            ctx.account = getattr(self.settings, "account_id", "") or ctx.account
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
        )
        return result

    return wrapped


class Completion:
    """Parse complete SSE frames across LF/CRLF and arbitrary chunk boundaries."""

    def __init__(self):
        self.buffer = b""
        self.data = []
        self.done = False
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
                        if (
                            isinstance(value, dict)
                            and value.get("type") == "message_stream_complete"
                        ):
                            self.done = True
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
        if settings.carpool_key and settings.carpool_origin and hasattr(settings, 'state_dir'):
            from .logbuffer import Buffer
            from pathlib import Path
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
        if not self.settings.carpool_key or not self.settings.carpool_origin:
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
            if row.get('error_class') not in ('', 'network_proxy', 'auth_session', 'cf_challenge', 'rate_limit', 'upstream_5xx', 'timeout', 'quota', 'invalid_request', 'internal', 'unknown'):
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

        for attempt, delay in enumerate((0, 1, 5, 15)):
            if delay:
                await asyncio.sleep(delay)
            try:
                async with AsyncSession(timeout=5, trust_env=False) as client:
                    r = await client.post(
                        self.settings.carpool_origin.rstrip("/") + "/internal/log",
                        json=payload,
                        headers={
                            "x-carpool-key": self.settings.carpool_key,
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


class Middleware:
    def __init__(self, app, reporter):
        self.app = app
        self.reporter = reporter

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]}
        given = headers.get("x-cs-trace", "")
        ctx = Context(
            trace=given if TRACE.fullmatch(given) else secrets.token_hex(8),
            request=safe(headers.get("x-request-id", ""), 64)
            or "".join(
                secrets.choice("23456789abcdefghkmnpqrstuvwxyz") for _ in range(12)
            ),
            sink=self.reporter,
        )
        hop = headers.get("x-cs-hop", "0")
        if hop.isdigit() and len(hop) <= 7:
            ctx.seq = min(int(hop), 1000000)
        token = CURRENT.set(ctx)
        start = time.monotonic()
        status = 500
        first = False
        complete = Completion()
        failed = ""
        sending = scope.get("method") == "POST" and scope["path"] in (
            "/backend-api/f/conversation",
            "/backend-api/conversation",
        )
        if sending:
            emit("send", "send.start", path=scope["path"], method="POST")

        async def wrapped(message):
            nonlocal status, first
            if message['type']=='websocket.close':
                status = 403 if not first else message.get('code',1000)
            if message['type']=='websocket.accept':
                first, status = True, 101
            if message["type"] == "http.response.start":
                status = message["status"]
                h = list(message.get("headers", []))
                h = [(k, v) for k, v in h if k.lower() != b"x-cs-trace"]
                h.append((b"x-cs-trace", ctx.trace.encode()))
                for k, v in h:
                    if k.lower() == b"x-request-id":
                        ctx.request = v.decode("latin-1")[:64]
                if not any(k.lower() == b"x-request-id" for k, v in h):
                    h.append((b"x-request-id", ctx.request.encode()))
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

        try:
            await self.app(scope, receive, wrapped)
        except asyncio.CancelledError:
            failed = "cancel"
            raise
        except BaseException as exc:
            failed = "timeout" if isinstance(exc, TimeoutError) else "internal"
            raise
        finally:
            if sending:
                ok = not failed and status < 400 and complete.done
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
                    else failed or error_class(status),
                )
            emit('boundary', 'client.complete', ok=not failed and status<400, status=status,
                error=ctx.stage if status>=400 else failed, path=ctx.route or route_template(scope['path']),
                method=ctx.method or scope.get('method','WS'),
                detail=f'phase {ctx.stage}; reason {ctx.reason}; origin {ctx.origin_class}; host {ctx.host}; upstream {ctx.upstream_status}; client {status}')
            CURRENT.reset(token)


def install(app, pool):
    reporter = Reporter(pool.template)
    app.state.event_reporter = reporter
    app.add_middleware(Middleware, reporter=reporter)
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
