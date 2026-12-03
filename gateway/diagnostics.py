"""Authenticated, same-origin browser observations; never an identity input."""
import json
import time
from collections import OrderedDict
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.responses import Response

from app import app
from utils import configs, diagnostics

_rates = OrderedDict()
_CATEGORIES = {'observer_ready', 'fetch_failed', 'http_error', 'javascript_error',
               'unhandled_rejection', 'resource_error'}


@app.post('/diagnostics/client')
async def client_diagnostic(request: Request):
    host = request.headers.get('host', '')
    origins = [configs.chat_website_origin, *configs.chat_origins.values()]
    if request.headers.getlist('origin') != [next((o for o in origins if urlsplit(o).netloc == host), '')]:
        raise HTTPException(403, 'Invalid diagnostic origin')
    from gateway.chat_access import current
    context = current()
    if context is None:
        if host != urlsplit(configs.chat_website_origin).netloc:
            raise HTTPException(401, 'Chat session required')
        from gateway.user import _current_email
        _current_email(request)
    trace = diagnostics._current.get() or {}
    user_id = trace.get('user_id')
    if not user_id:
        raise HTTPException(401, 'Session required')
    now = time.monotonic()
    start, count = _rates.pop(user_id, (now, 0))
    if now - start >= 60:
        start, count = now, 0
    _rates[user_id] = (start, count + 1)
    while len(_rates) > 4096:
        _rates.popitem(last=False)
    if count >= 30:
        raise HTTPException(429, 'Diagnostic rate limit')
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 2048:
            raise HTTPException(413, 'Diagnostic too large')
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(400, 'Invalid diagnostic') from None
    if (not isinstance(payload, dict) or not isinstance(payload.get('category'), str)
            or payload['category'] not in _CATEGORIES):
        raise HTTPException(400, 'Invalid diagnostic category')
    fields = {'category': payload['category']}
    if payload.get('operation') in ('init', 'models', 'conversation', 'history', 'entry', 'other'):
        fields['operation'] = payload['operation']
    for key in ('page_id', 'related_request_id'):
        value = payload.get(key)
        if isinstance(value, str) and diagnostics._UUID.fullmatch(value):
            fields[key] = value
    if type(payload.get('status')) is int and 0 <= payload['status'] <= 599:
        fields['status'] = payload['status']
    # No client-selected user/account, message, URL, stack, title or error text.
    diagnostics.event('browser_report', **fields)
    return Response(status_code=204, headers={'Cache-Control': 'no-store'})
