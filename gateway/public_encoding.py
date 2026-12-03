"""Negotiated compression of public static bytes; never wrap HTML/APIs or SSE."""
from collections import OrderedDict
import gzip
import hashlib
import threading

import brotli
from starlette.responses import Response

MAX_CACHE_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 1024
_cache = OrderedDict()
_cache_bytes = 0
_lock = threading.Lock()
_TYPES = {'text/css', 'application/javascript', 'text/javascript', 'image/svg+xml', 'application/wasm'}


def _encoding(value):
    qualities = {}
    for item in value.lower().split(','):
        name, *parameters = item.strip().split(';')
        quality = 1.0
        for parameter in parameters:
            if parameter.strip().startswith('q='):
                try:
                    quality = float(parameter.strip()[2:])
                except ValueError:
                    quality = 0.0
        qualities[name] = quality if 0 <= quality <= 1 else 0.0
    choices = [(qualities.get(name, qualities.get('*', 0)), name) for name in ('gzip', 'br')]
    # Prefer Brotli at equal quality; honor explicit refusals including q=0.
    quality, name = max(choices, key=lambda item: (item[0], item[1] == 'br'))
    return name if quality > 0 and quality >= qualities.get('identity', 0) else None


def _compressed(body, encoding):
    global _cache_bytes
    key = (encoding, hashlib.sha256(body).digest())
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    # Callers run in FastAPI's sync worker or the disk cache's worker, never
    # compress megabyte bundles on the event loop or on every cache hit.
    content = (brotli.compress(body, quality=6) if encoding == 'br'
               else gzip.compress(body, compresslevel=6, mtime=0))
    with _lock:
        if key not in _cache and len(content) <= MAX_CACHE_BYTES:
            while _cache and (_cache_bytes + len(content) > MAX_CACHE_BYTES or len(_cache) >= MAX_ENTRIES):
                _, removed = _cache.popitem(last=False)
                _cache_bytes -= len(removed)
            _cache[key] = content
            _cache_bytes += len(content)
    return content


def public_response(body, headers, accept_encoding=''):
    """Keep identity fallback and cache headers; decoded output is identical."""
    headers = {key.lower(): value for key, value in headers.items()}
    policy = {part.strip().split('=')[0] for part in headers.get('cache-control', '').lower().split(',')}
    if ('public' not in policy or 'set-cookie' in headers or 'content-encoding' in headers
            or policy & {'private', 'no-store', 'no-transform'}
            or headers.get('content-type', '').split(';')[0].strip().lower() not in _TYPES):
        return Response(body, headers=headers)
    vary = [part.strip() for part in headers.get('vary', '').split(',') if part.strip()]
    if not any(part.lower() in ('*', 'accept-encoding') for part in vary):
        vary.append('Accept-Encoding')
    headers['vary'] = ', '.join(vary)
    encoding = _encoding(accept_encoding)
    if encoding and len(body) >= 1024:
        compressed = _compressed(body, encoding)
        if len(compressed) < len(body):
            body = compressed
            headers['content-encoding'] = encoding
            headers.pop('etag', None)  # An identity strong validator cannot describe another representation.
    headers['content-length'] = str(len(body))
    return Response(body, headers=headers)
