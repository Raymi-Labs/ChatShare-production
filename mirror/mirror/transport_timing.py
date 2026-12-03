"""HTML navigation transport observations; never log headers, bodies or peers."""
import asyncio
from contextvars import ContextVar
from datetime import timedelta
import json
import math
import re
import time
from urllib.parse import urlsplit

from curl_cffi.const import CurlInfo
from curl_cffi.requests import AsyncSession

from .observability import emit

BEFORE_DISPATCH = ContextVar('transport_before_dispatch', default=None)
CURRENT = ContextVar('transport_timing', default=None)
INFOS = {
    CurlInfo.NAMELOOKUP_TIME: 'dns_ms',
    CurlInfo.CONNECT_TIME: 'connect_ms',
    CurlInfo.APPCONNECT_TIME: 'tls_ms',
    CurlInfo.PRETRANSFER_TIME: 'pretransfer_ms',
    CurlInfo.STARTTRANSFER_TIME: 'starttransfer_ms',
    CurlInfo.TOTAL_TIME: 'curl_ms',
}
COUNTS = {CurlInfo.NUM_CONNECTS: 'new_connections',
          CurlInfo.HTTP_VERSION: 'http_version'}
CURL_INFOS = tuple(INFOS) + tuple(COUNTS)


class PoolAcquireTimeout(TimeoutError):
    """No handle acquired; no upstream request sent."""


class TimedAsyncSession(AsyncSession):
    def holders(self):
        groups = {}
        now = time.monotonic()
        for route, began in getattr(self, '_timed_handles', {}).values():
            group = groups.setdefault(route, {'route': route, 'count': 0, 'oldest_ms': 0})
            group['count'] += 1
            group['oldest_ms'] = max(group['oldest_ms'], int((now - began) * 1000))
        return list(groups.values())

    def push_curl(self, curl):
        getattr(self, '_timed_handles', {}).pop(id(curl), None)
        return super().push_curl(curl)

    async def pop_curl(self):
        row = CURRENT.get()
        if row is not None:
            row['pool_empty'] = self.pool.empty()
            if row['pool_empty']:
                row['holders'] = self.holders()
        began = time.monotonic()
        try:
            if getattr(self, 'acquire_timeout', None) is not None:
                try:
                    handle = await asyncio.wait_for(super().pop_curl(), self.acquire_timeout)
                except asyncio.TimeoutError as exc:
                    raise PoolAcquireTimeout('upload transport busy') from exc
            else:
                handle = await super().pop_curl()
            check = BEFORE_DISPATCH.get()
            if check is not None:
                try:
                    check()
                except BaseException:
                    self.push_curl(handle)
                    raise
            if not hasattr(self, '_timed_handles'):
                self._timed_handles = {}
            self._timed_handles[id(handle)] = ((row or {}).get('route', 'other'), time.monotonic())
            return handle
        finally:
            # Includes handle construction on an empty slot, not just Queue.get.
            if row is not None:
                row['acquire_ms'] = round((time.monotonic() - began) * 1000, 3)


def route_group(path):
    # Fixed vocabulary only: never emit account, conversation or asset IDs.
    if path.startswith('/ces/'):
        return 'telemetry'
    if path.startswith('/images/'):
        return 'images'
    if path.startswith(('/cdn/', '/_next/', '/common/')):
        return 'assets'
    if path in ('/backend-api/f/conversation', '/backend-api/conversation'):
        return 'send'
    if path.startswith('/backend-api/ecosystem/'):
        return 'widget'
    if path.startswith('/backend-api/conversations'):
        return 'history'
    if path.startswith('/backend-api/'):
        return 'api'
    if re.fullmatch(r'/|/c/[A-Za-z0-9_-]{1,128}', path):
        return 'document'
    return 'other'


async def request(session, *, before_dispatch=None, **kwargs):
    path = urlsplit(kwargs['url']).path
    from . import upload_flow
    upload = upload_flow.api(path) or upload_flow.blob(kwargs['url'])
    observe = upload or (kwargs['method'] == 'GET' and re.fullmatch(r'/|/c/[A-Za-z0-9_-]{1,128}', path))
    row = {'route': 'upload' if upload else route_group(path)}
    token = CURRENT.set(row)
    before_token = BEFORE_DISPATCH.set(before_dispatch)
    began = time.monotonic()
    try:
        response = await session.request(**kwargs)
        if not observe:
            return response
        wall = (time.monotonic() - began) * 1000
        holders = row.pop('holders', [])
        try:
            elapsed = getattr(response, 'elapsed', None)
        except RuntimeError:
            # httpx-backed test transports expose elapsed only after body read.
            # A missing timing snapshot must never break the streamed response.
            elapsed = None
        if isinstance(elapsed, timedelta):
            elapsed = elapsed.total_seconds() * 1000
            if math.isfinite(elapsed) and elapsed >= 0:
                row['elapsed_ms'] = round(elapsed, 3)
        infos = getattr(response, 'infos', {})
        for info, name in INFOS.items():
            value = infos.get(info)
            if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
                row[name] = round(value * 1000, 3)
        for info, name in COUNTS.items():
            value = infos.get(info)
            if isinstance(value, int) and value >= 0:
                row[name] = value
        row['return_ms'] = round(wall, 3)
        emit('transport', 'transport.open_timing', status=response.status_code,
             ms=int(wall), method=kwargs['method'], path='/__upload/transfer' if upload_flow.blob(kwargs['url']) else path,
             detail=json.dumps(row, separators=(',', ':')))
        # Separate bounded rows preserve the existing 300-character detail cap.
        for holder in holders:
            emit('transport', 'transport.pool_holder', status=200,
                 detail=json.dumps(holder, separators=(',', ':')))
        return response
    except Exception as exc:
        if upload:
            fields = {'route': 'upload', 'phase': 'open_failed',
                      'error': type(exc).__name__, 'acquire_ms': row.get('acquire_ms', 0)}
            emit('transport', 'transport.open_timing', status=0,
                 ms=int((time.monotonic()-began)*1000), method=kwargs['method'],
                 path='/__upload/transfer' if upload_flow.blob(kwargs['url']) else path,
                 detail=json.dumps(fields, separators=(',', ':')))
        raise
    finally:
        CURRENT.reset(token)
        BEFORE_DISPATCH.reset(before_token)
