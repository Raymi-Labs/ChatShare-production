"""Independent durable telemetry with one authenticated legacy/batch receiver."""

from __future__ import annotations
import asyncio
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from .. import ids, requestlog
from ..logging import TRACE, Event, Span, Trace, current_trace, event, write_on, safe_path
from .. import tracecontext


def trusted_caller(headers, internal_key="", client_keys=None):
    """Who may hand control a request number.

    * the edge, which clears then sets X-CS-Edge-Trusted only after mTLS;
    * mirror, with the shared internal key (any path — it calls /internal/ and /v1/);
    * the business site, with its integration client id + bearer secret.
    Everyone else gets a fresh number.
    """
    if headers.get("x-cs-edge-trusted", "") == "1":
        return True
    given = headers.get("x-mirror-internal-key", "")
    if internal_key and given and hmac.compare_digest(given.encode(), internal_key.encode()):
        return True
    cid = headers.get("x-mirror-client", "")
    secret = (client_keys or {}).get(cid)
    raw = headers.get("authorization", "")
    return bool(secret and raw and hmac.compare_digest(raw.encode(), ("Bearer " + secret).encode()))


class TraceMiddleware:
    def __init__(self, app, writer, key="", client_keys=None):
        self.app, self.writer, self.key = app, writer, key
        self.client_keys = client_keys or {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path", "").startswith(("/static/", "/internal/log")):
            return await self.app(scope, receive, send)
        incoming = {
            k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]
        }
        trusted = trusted_caller(incoming, self.key, self.client_keys)
        chosen = tracecontext.inbound(incoming, trusted)
        ctx = Trace(
            trace_id=tracecontext.legacy_trace(chosen.request_id),
            request_id=chosen.request_id,
        )
        hop = incoming.get("x-cs-hop", "0")
        if trusted and hop.isdigit():
            ctx.seq = min(int(hop), 1000000)
        scope.setdefault("state", {}).update(
            trace_id=ctx.trace_id, request_id=ctx.request_id
        )
        token = current_trace.set(ctx)
        start = time.monotonic()
        status = 500
        # Logging v2: no IP in logs (decision 2026-11-02). Identity is the
        # business user id the site sends, never the peer address.
        common = {
            "path": scope["path"],
            "method": scope["method"],
            "email": "",
        }
        await asyncio.to_thread(self.writer.submit, event("ingress", "http.request", **common))

        async def wrapped(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = list(message.get("headers", []))
                headers = [(k, v) for k, v in headers if k.lower() not in (b"x-cs-trace", b"x-request-id")]
                headers.extend(tracecontext.response_headers(ctx.request_id))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, wrapped)
        finally:
            ms = int((time.monotonic() - start) * 1000)
            error = (
                ""
                if status < 400
                else "internal"
                if status >= 500
                else "invalid_request"
            )
            await asyncio.to_thread(self.writer.submit,
                event(
                    "ingress",
                    "http.response",
                    ok=int(status < 400),
                    status=status,
                    duration_ms=ms,
                    error_class=error,
                    detail=f"{scope['method']} {safe_path(common['path'])} → {status}",
                    **common,
                )
            )
            if status >= 400 or ms >= 2000:
                await asyncio.to_thread(self.writer.submit,
                    Span(
                        int(time.time()),
                        ctx.trace_id,
                        ctx.next(),
                        "carpool",
                        "request",
                        status,
                        ms,
                        error,
                    )
                )
            current_trace.reset(token)


def internal_router(db_getter, key, writer_getter=None):
    router = APIRouter()
    if not key:
        return router

    @router.post("/internal/log")
    async def ingest(request: Request):
        given = request.headers.get("x-mirror-internal-key", "")
        if not hmac.compare_digest(given.encode(), key.encode()):
            return JSONResponse({"error": "denied"}, 403)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 256000:
                return JSONResponse({"error": "too large"}, 413)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError()
            entries = body.get("events")
            spans = body.get("spans", [])
            if entries is None:
                entries = [
                    {
                        "source": "mirror",
                        "category": "send",
                        "event": "send.complete"
                        if body.get("ok", True)
                        else "send.fail",
                        "ok": int(bool(body.get("ok", True))),
                        "request_id": str(body.get("request_id", "")),
                        "account_id": str(body.get("account_id", "")),
                        "seat": str(body.get("seat", "")),
                        "duration_ms": int(body.get("ms", 0)),
                        "detail": str(body.get("detail", "")),
                    }
                ]
            if (
                not isinstance(entries, list)
                or not isinstance(spans, list)
                or len(entries) + len(spans) > 100
            ):
                raise ValueError()
            rows = [Event(**{**r, "source": "mirror"}) for r in entries] + [
                Span(**r) for r in spans
            ]

            def save(c):
                write_on(c, rows)
                for r in rows:
                    if isinstance(r, Event):
                        requestlog.record_on(
                            c,
                            "mirror",
                            r.event,
                            bool(r.ok),
                            r.request_id,
                            r.account_id + "/" + r.seat,
                            r.duration_ms,
                            r.detail,
                            r.at,
                        )

            if writer_getter:
                producer = body.get('producer_id')
                storage = body.get('storage')
                if producer is not None or storage is not None:
                    if not isinstance(producer, str) or not re.fullmatch(r'[a-f0-9]{32}', producer) or not isinstance(storage, dict):
                        raise ValueError('invalid producer')
                    if not {'bytes', 'backlog'} <= storage.keys() or set(storage) - {'bytes', 'backlog', 'failures', 'rejected'}:
                        raise ValueError('invalid producer status')
                    if any(type(v) is not int or v < 0 or v > 2**63-1 for v in storage.values()):
                        raise ValueError('invalid producer counters')
                identity = body.get('batch_id')
                if identity is not None and (not isinstance(identity, str) or
                        not re.fullmatch(r'[a-f0-9]{32}', identity)):
                    raise ValueError('invalid batch identity')
                identities = body.get('event_ids')
                if identities is not None and (not isinstance(identities, list) or
                        len(identities) != len(rows) or any(not isinstance(v, str) or
                        not re.fullmatch(r'[a-f0-9]{32}', v) for v in identities)):
                    raise ValueError('invalid event identities')
                accepted = await asyncio.to_thread(lambda: writer_getter().accept(
                    rows, identity, ['mirror:' + v for v in identities] if identities else None))
                if producer:
                    await asyncio.to_thread(lambda: writer_getter().report_source(producer, storage))
                if not accepted:
                    return JSONResponse({'error': 'storage unavailable', 'accepted': 0}, 503)
            else:
                await db_getter().run(save)
        except (ValueError, TypeError, KeyError):
            if writer_getter:
                await asyncio.to_thread(writer_getter().note, 'rejected')
            return JSONResponse({"error": "invalid metadata"}, 400)
        except (sqlite3.Error, OSError):
            print('{"evt":"log.ingest_unavailable"}', flush=True)
            return JSONResponse({'error': 'storage unavailable', 'accepted': 0}, 503)
        return {"ok": True, "accepted": len(rows)}

    return router


def install(app, db_getter, settings, *, business_jobs=True):
    # Dynamic DB getter respects application/test ownership, no global connection clone.
    class Database:
        def __getattr__(self, name):
            return getattr(db_getter(), name)

    from .storage import store_for

    class DynamicWriter:
        def submit(self, row):
            try:
                return store_for(db_getter()).submit(row)
            except (sqlite3.Error, OSError):
                print('{"evt":"log.rejected","reason":"storage_unavailable"}', flush=True)
                return False

        def __getattr__(self, name):
            return getattr(store_for(db_getter()), name)

    writer = DynamicWriter()
    app.state.event_writer = writer
    client_keys = {cid: cfg.get("secret", "") for cid, cfg in (getattr(settings, "clients", None) or {}).items()
                   if isinstance(cfg, dict) and isinstance(cfg.get("secret"), str)}
    app.add_middleware(TraceMiddleware, writer=writer, key=settings.entry_key, client_keys=client_keys)
    app.include_router(internal_router(db_getter, settings.entry_key, lambda: store_for(db_getter())))
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with previous(application):
            writer.start()
            async def maintenance():
                from .rollup import execute
                from .. import clock
                while True:
                    try:
                        await execute(db_getter(), {'kind':'log.purge'}, 'mirror-control', clock.now())
                    except (sqlite3.Error, OSError):
                        print('{"evt":"log.maintenance_failed"}', flush=True)
                    await asyncio.sleep(3600)
            workers = [asyncio.create_task(maintenance())]
            try:
                yield
            finally:
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                await asyncio.to_thread(writer.close)

    app.router.lifespan_context = lifespan
