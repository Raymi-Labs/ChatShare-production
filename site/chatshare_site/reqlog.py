"""Logging v2: one JSON line per request on stdout (shipped to VictoriaLogs).

Fields are fixed and safe: request number, layer, route template, status,
duration, user id and email of the signed-in user. Never: IP, query string,
cookies, request or response bodies, upstream credentials.

`upstream_status` / `account_id` / `seat` / `slot_id` are filled when the
request reached the mirror control plane through MirrorClient (see
``note_upstream``); the site itself does not know them otherwise.
"""
import contextvars
import json
import re
import sys
import time

from . import requestctx

_SEGMENT = re.compile(r'/(?:[0-9a-f]{8,}|[A-Za-z0-9_-]{20,}|\d+)(?=/|$)')
_upstream: contextvars.ContextVar[dict | None] = contextvars.ContextVar('chatshare_upstream', default=None)


def route(path: str) -> str:
    """Path without identifiers: /orders/abc123… → /orders/{id}."""
    return _SEGMENT.sub('/{id}', path.split('?', 1)[0])[:200]


def begin() -> object:
    return _upstream.set({})


def end(token) -> None:
    _upstream.reset(token)


def note_upstream(status: int, ms: int, **ids) -> None:
    """Called by MirrorClient after each control call in this request."""
    box = _upstream.get()
    if box is None:
        return
    box['upstream_status'] = int(status)
    box['upstream_ms'] = box.get('upstream_ms', 0) + int(ms)
    for key in ('account_id', 'seat', 'slot_id'):
        value = ids.get(key)
        if isinstance(value, str) and value:
            box[key] = value[:64]


def request(req, status: int, duration_ms: int, stream=None) -> None:
    if req.url.path.startswith('/static/') or req.url.path == '/healthz':
        return
    user = getattr(req.state, 'user', None) or {}
    box = _upstream.get() or {}
    row = {
        '_time': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'service': 'commercial-site', 'layer': 'site', 'kind': 'request',
        'request_id': requestctx.peek() or getattr(req.state, 'request_id', ''),
        'method': req.method, 'route': route(req.url.path),
        'status': int(status), 'duration_ms': int(duration_ms),
        'upstream_status': box.get('upstream_status', 0),
        'upstream_ms': box.get('upstream_ms', 0),
        'account_id': box.get('account_id', ''), 'seat': box.get('seat', ''),
        'slot_id': box.get('slot_id', ''),
        'user_id': str(user.get('id', '') or ''),
        'email': str(user.get('email', '') or ''),
    }
    print(json.dumps(row, ensure_ascii=False, separators=(',', ':')), file=stream or sys.stdout, flush=True)
