"""Bounded, persistent cache of final anonymous CDN bytes (never HTML or APIs)."""
import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from utils import configs, resp_cache
from gateway.public_encoding import public_response

ROOT = Path('data/public-assets')
MAX_BYTES = 512 * 1024 * 1024
MAX_ENTRY = 16 * 1024 * 1024
TTL = 30 * 86400
# A code change invalidates rewritten output, without reusing old-origin bytes.
REWRITE_VERSION = hashlib.sha256(b''.join(
    Path(__file__).with_name(name).read_bytes()
    for name in ('reverseProxy.py', 'ws_relay.py'))).hexdigest()
_disk_lock = threading.Lock()
_disk_root = None
_disk_bytes = 0
_disk_entries = 0
_HEADERS = {b'content-type', b'cache-control', b'expires'}


def _paths(scope):
    if (scope.get('method') not in ('GET', 'HEAD') or scope.get('query_string', b'') not in (b'', b'chatshare_recover=1')
            or not resp_cache.public_asset_path(scope.get('path', ''))):
        return None
    hosts = [value for key, value in scope['headers'] if key == b'host']
    if len(hosts) != 1:
        return None
    # Only the configured mirror hosts. Connector and website routes are separate.
    if hosts[0].decode('latin1') not in configs.chat_hosts.values():
        return None
    variant = [REWRITE_VERSION, scope.get('scheme'), hosts[0].decode('latin1'),
               scope['path'], configs.file_host, configs.voice_host]
    digest = hashlib.sha256(json.dumps(variant).encode()).hexdigest()
    return ROOT / (digest + '.body'), ROOT / (digest + '.json')


def _lookup(paths, accept_encoding=""):
    body, meta = paths
    try:
        stat = body.stat()
        if not 0 < stat.st_size <= MAX_ENTRY or time.time() - stat.st_mtime >= TTL:
            return None
        headers = json.loads(meta.read_text())
        if (not isinstance(headers, dict) or any(not isinstance(v, str) for v in headers.values())
                or not set(headers) <= {k.decode() for k in _HEADERS}):
            return None
        # Read in the worker before returning: eviction cannot unlink a file
        # between a FileResponse stat and its later asynchronous open.
        return public_response(body.read_bytes(), {
            **headers, 'x-asset-cache': 'disk', 'x-resp-cache': 'hit',
        }, accept_encoding)
    except (OSError, ValueError):
        return None


def _write(paths, body, headers):
    with _disk_lock:
        _write_locked(paths, body, headers)


def _write_locked(paths, body, headers):
    global _disk_root, _disk_bytes, _disk_entries
    ROOT.mkdir(parents=True, exist_ok=True)
    if _disk_root != ROOT:
        files = list(ROOT.glob('*.body'))
        _disk_bytes = sum(p.stat().st_size for p in files)
        _disk_entries = len(files)
        _disk_root = ROOT
    previous = paths[0].stat().st_size if paths[0].exists() else 0
    # Scan only at capacity, not once per resource in a 300-script page.
    if _disk_bytes + len(body) - previous > MAX_BYTES or _disk_entries >= 4096:
        for old in sorted(ROOT.glob('*.body'), key=lambda p: p.stat().st_mtime):
            _disk_bytes -= old.stat().st_size
            _disk_entries -= 1
            old.unlink(missing_ok=True)
            old.with_suffix('.json').unlink(missing_ok=True)
            if old == paths[0]:
                previous = 0
            if _disk_bytes + len(body) - previous <= MAX_BYTES and _disk_entries < 4096:
                break
    for destination, content in ((paths[0], body), (paths[1], json.dumps(headers).encode())):
        fd, name = tempfile.mkstemp(dir=ROOT, prefix='.writing-')
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(content)
            os.replace(name, destination)
        finally:
            Path(name).unlink(missing_ok=True)
    _disk_bytes += len(body) - previous
    _disk_entries += int(previous == 0)


class PublicAssetCache:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        paths = _paths(scope) if scope['type'] == 'http' else None
        if paths is None:
            return await self.app(scope, receive, send)
        accept_encoding = ','.join(value.decode('latin1') for key, value in scope['headers']
                                   if key == b'accept-encoding')
        cached = await run_in_threadpool(_lookup, paths, accept_encoding)
        if cached is not None:
            if scope['method'] == 'HEAD':
                cached.body = b''  # Keep the GET Content-Length, send no body.
            return await cached(scope, receive, send)
        body, headers = bytearray(), None

        async def capture(message):
            nonlocal headers
            if message['type'] == 'http.response.start':
                raw = dict(message.get('headers', []))
                content_type = raw.get(b'content-type', b'').lower()
                cache_control = raw.get(b'cache-control', b'').lower()
                if (scope['method'] == 'GET' and message['status'] == 200
                        and b'set-cookie' not in raw and b'content-encoding' not in raw
                        and b'text/html' not in content_type and b'json' not in content_type
                        and b'no-store' not in cache_control and b'private' not in cache_control
                        and content_type):
                    headers = {k.decode(): v.decode('latin1') for k, v in raw.items() if k in _HEADERS}
            elif message['type'] == 'http.response.body' and headers is not None:
                chunk = message.get('body', b'')
                if len(body) + len(chunk) <= MAX_ENTRY:
                    body.extend(chunk)
                else:
                    headers = None
                    body.clear()
            await send(message)
            if (message['type'] == 'http.response.body' and not message.get('more_body')
                    and headers is not None and body):
                try:
                    await run_in_threadpool(_write, paths, bytes(body), headers)
                except OSError:
                    # Disk cache is optional; an already delivered response stays successful.
                    from utils.Logger import logger
                    logger.warning('[public-assets] cache write unavailable')
        await self.app(scope, receive, capture)
