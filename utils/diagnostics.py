"""Bounded, body-free support traces. Identity is bound only by server code.

The queue never blocks a request; a full queue/disk failure is visible on stderr.
Each worker owns its rotating file. Retention is bounded across worker restarts.
"""
import asyncio
import json
import logging
import logging.handlers
import os
import queue
import re
import threading
import time
import uuid
from contextvars import ContextVar
from pathlib import Path

_current = ContextVar('support_trace', default=None)
_queue = queue.Queue(maxsize=4096)
_lock = threading.Lock()
_worker = None
_last_warning = 0
_LABEL = re.compile(r'^[a-zA-Z0-9_.:-]{1,100}$')
_UUID = re.compile(r'^[a-f0-9]{32}$')
_FIELDS = set('user_id entitlement_id tier account_id identity_state reason status attempt '
              'duration_ms error_type usage_id outcome terminal error_frame network_kind '
              'upstream_status page_id related_request_id category ws_code ttfb_ms proxy_id '
              'to_client_frames to_upstream_frames operation error_location'.split())
_PARTS = set(('backend-api backend-alt conversation conversations init models accounts check '
              'sentinel heartbeat prepare finalize resume stop generate title onboarding '
              'chat enter start authorize consume validate free trial promotion-plus promotion-pro '
              'dashboard signin benefits account usage api auth session files download content '
              'attachments celsius ws-relay ref diagnostics client settings subscriptions '
              'me user feature-quotas status public assets website-assets c g f '
              'chat-requirements chat-requirements-prepare register').split())


def route(path):
    # Never persist a raw URL, conversation ID, filename or socket capability.
    return '/' + '/'.join(p if p in _PARTS else ':id'
                          for p in path.split('?', 1)[0].split('/') if p)[:180]


def directory():
    from utils import store
    return Path(store._db_path()).resolve().parent / 'diagnostics'


def _warn():
    global _last_warning
    now = time.monotonic()
    if now - _last_warning > 60:
        _last_warning = now
        logging.getLogger(__name__).warning('support_diagnostics_dropped: queue or storage unavailable')


def _prune(folder, active):
    files = []
    for path in folder.glob('requests-*.jsonl*'):
        try:
            files.append((path, path.stat()))
        except FileNotFoundError:
            continue
    files.sort(key=lambda item: item[1].st_mtime, reverse=True)
    size = 0
    for path, stat in files:
        size += stat.st_size
        live = False
        match = re.fullmatch(r'requests-(\d+)\.jsonl', path.name)
        if match:
            try:
                os.kill(int(match[1]), 0)
                live = True
            except ProcessLookupError:
                pass
            except PermissionError:
                live = True
        if path != active and not live and (size > 128 * 1024 * 1024 or stat.st_mtime < time.time() - 14 * 86400):
            path.unlink(missing_ok=True)


def _write():
    handler = None
    last_prune = 0
    while True:
        item = _queue.get()
        try:
            folder = directory()
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            active = folder / f'requests-{os.getpid()}.jsonl'
            if handler is None:
                handler = logging.handlers.RotatingFileHandler(active, maxBytes=8 * 1024 * 1024,
                                                              backupCount=3, encoding='utf-8')
                os.chmod(active, 0o600)
                handler.handleError = lambda record: _warn()
            if time.monotonic() - last_prune > 60:
                _prune(folder, active)
                last_prune = time.monotonic()
            record = logging.LogRecord('support', logging.INFO, '', 0, json.dumps(item, ensure_ascii=True), (), None)
            handler.emit(record)
        except Exception:
            _warn()
        finally:
            _queue.task_done()


def _emit(item):
    global _worker
    try:
        with _lock:
            if _worker is None:
                _worker = threading.Thread(target=_write, name='support-diagnostics', daemon=True)
                _worker.start()
        _queue.put_nowait(item)
    except Exception:
        _warn()


def _safe(fields):
    return {key: value for key, value in fields.items() if key in _FIELDS and
            (type(value) in (int, bool) or (type(value) is float and abs(value) < 1e12)
             or (isinstance(value, str) and _LABEL.fullmatch(value)))}


def bind(**fields):
    context = _current.get()
    if context is not None:
        context.update(_safe(fields))


def event(name, **fields):
    context = _current.get()
    if context is not None and _LABEL.fullmatch(name):
        _emit({**context, **_safe(fields), 'event': name, 'ts': time.time()})


def exception_fields(exc):
    # Code location only: no exception message, source line, locals or stack dump.
    leaf = exc
    for _ in range(4):
        children = getattr(leaf, 'exceptions', ())
        next_exc = children[0] if children else leaf.__cause__
        if next_exc is None:
            break
        leaf = next_exc
    tb = leaf.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    fields = {'error_type': type(leaf).__name__}
    if tb is not None:
        fields['error_location'] = f'{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}'
    return fields


async def http_exception_handler(request, exc):
    from fastapi.exception_handlers import http_exception_handler as original
    reasons = {
        'protocol_unsupported: conversation cannot be classified': 'conversation_unclassified',
        'protocol_unsupported: model cannot be classified': 'model_unclassified',
        'protocol_unsupported: model catalog unavailable': 'model_catalog_unavailable',
        'protocol_unsupported: invalid conversation payload': 'conversation_payload_invalid',
        'protocol_unsupported: invalid conversation identifier': 'conversation_id_invalid',
    }
    reason = reasons.get(exc.detail, 'http_rejected') if isinstance(exc.detail, str) else 'http_rejected'
    event('http_rejected', status=exc.status_code, reason=reason, **exception_fields(exc))
    return await original(request, exc)


def identity(context, state='authorized'):
    bind(**{key: getattr(context, key) for key in ('user_id', 'entitlement_id', 'tier', 'account_id')},
         identity_state=state)
    event('identity_bound')


def failed_session(secret, host):
    """Diagnostic attribution only. NEVER used as an authorization decision."""
    if not 32 <= len(secret) <= 512:
        return
    try:
        from utils import chat_sessions, store
        with store._connect() as conn:
            row = conn.execute('SELECT user_id,entitlement_id,account_id FROM chat_sessions '
                               'WHERE session_digest=? AND host=?',
                               (chat_sessions._digest(secret), host)).fetchone()
        if row:
            bind(user_id=row[0], entitlement_id=row[1], account_id=row[2], identity_state='rejected_session')
    except Exception:
        event('identity_lookup_failed')


class DiagnosticsMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            return await self.app(scope, receive, send)
        from utils.resp_cache import public_asset_path
        if scope.get('method') in ('GET', 'HEAD') and (
                public_asset_path(scope.get('path', '')) or scope.get('path', '').startswith('/website-assets/')):
            return await self.app(scope, receive, send)
        context = {'request_id': uuid.uuid4().hex, 'route': route(scope.get('path', '')),
                   'transport': scope['type'], 'method': scope.get('method', 'WS')
                   if scope.get('method', 'WS') in ('GET', 'HEAD', 'POST', 'PATCH', 'PUT', 'DELETE', 'OPTIONS', 'WS') else 'OTHER'}
        page = dict(scope.get('headers', [])).get(b'x-chatshare-page', b'').decode('ascii', errors='ignore')
        if _UUID.fullmatch(page):
            context['page_id'] = page
        marker = _current.set(context)
        started = time.monotonic()
        status = 0
        outcome = 'incomplete'

        async def observed_receive():
            nonlocal outcome
            message = await receive()
            if message['type'] in ('http.disconnect', 'websocket.disconnect'):
                outcome = 'disconnected'
                event('client_disconnected', ws_code=message.get('code', 0))
            return message

        async def observed_send(message):
            nonlocal status, outcome
            kind = message['type']
            if kind == 'http.response.start':
                status = message['status']
                bind(ttfb_ms=round((time.monotonic() - started) * 1000, 2))
                message = {**message, 'headers': [*( (k, v) for k, v in message.get('headers', [])
                            if k.lower() != b'x-request-id'), (b'x-request-id', context['request_id'].encode())]}
            elif kind == 'websocket.accept':
                status = 101
                event('websocket_accepted')
            elif kind == 'websocket.close':
                bind(ws_code=message.get('code', 0))
                if status == 0:
                    status = 403
            await send(message)
            if kind == 'http.response.body' and not message.get('more_body', False):
                outcome = 'response_complete'
            elif kind == 'websocket.close':
                outcome = 'socket_closed'
        try:
            await self.app(scope, observed_receive, observed_send)
        except BaseException as exc:
            outcome = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'exception'
            event('request_exception', **exception_fields(exc))
            raise
        finally:
            event('request_end', status=status, outcome=outcome,
                  duration_ms=round((time.monotonic() - started) * 1000, 2))
            _current.reset(marker)
