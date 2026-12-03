"""Offline captured-page replay over real HTTP, including local network throttling.

No production database, credentials, writes or scheduled tasks. The fixture is
private/ignored. This compares transport costs, not upstream service latency.
"""
import argparse
import gzip
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import uvicorn
from gateway.public_encoding import public_response
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route

parser = argparse.ArgumentParser()
parser.add_argument('--port', type=int, required=True)
parser.add_argument('--candidate', action='store_true')
parser.add_argument('--fixtures', type=Path, default=Path('perf/artifacts/capture'))
args = parser.parse_args()
origin = f'http://127.0.0.1:{args.port}'
fixtures = {}
public_originals = {}
for directory in args.fixtures.iterdir():
    if not directory.is_dir():
        continue
    rows = json.loads((directory/'index.json').read_text())
    fixtures[directory.name] = {}
    for row in rows:
        parsed = urlsplit(row['url'])
        body = (directory/row['file']).read_bytes()
        if row['method'] == 'GET' and row['status'] == 200 and re.match(r'^/(?:cdn/)?assets/[A-Za-z0-9_./-]+$', parsed.path):
            public_originals[(parsed.hostname, parsed.path)] = (body, row['type'])
        if any(t in row['type'] for t in ['json', 'javascript', 'html', 'css', 'text/']):
            # Identical relocation for A/B, not an optimization. All fixture endpoints
            # remain local; unknown endpoints return 404 instead of contacting upstream.
            body = re.sub(rb'https://(?:[A-Za-z0-9_-]+\.)*chatshare\.tv', origin.encode(), body)
            body = re.sub(rb'wss://(?:[A-Za-z0-9_-]+\.)*chatshare\.tv', origin.replace('http:', 'ws:').encode(), body)
        row = {**row, 'body': body}
        fixtures[directory.name][(row['method'], parsed.path, parsed.query)] = row


# Captures may stop while low-priority public sprites/workers are still loading.
# Reuse only an identical, content-addressed public asset recorded in another
# tier. Private/API fixtures never fall back to another account or tier.
shared_assets = {}
ambiguous = set()
for fixture in fixtures.values():
    for key, row in fixture.items():
        if key[0] == 'GET' and row['status'] == 200 and re.match(r'^/(?:cdn/)?assets/', key[1]):
            previous = shared_assets.get(key)
            if previous and previous['body'] != row['body']:
                ambiguous.add(key)
            shared_assets[key] = row
for key in ambiguous:
    shared_assets.pop(key)


def baseline(body, headers, accept):
    # Mirror nginx gzip level 5. The website currently gzips only HTML.
    if 'gzip' in accept and len(body) >= 1024 and (
        headers['content-type'].startswith('text/html') or
        ('website-assets' not in headers.get('x-fixture-path', '') and any(
            t in headers['content-type'] for t in ['css','javascript','svg','wasm']))):
        body = gzip.compress(body, compresslevel=5, mtime=0)
        headers = {**headers, 'content-encoding': 'gzip', 'vary': 'Accept-Encoding'}
    return Response(body, headers=headers)


def endpoint(request):
    if request.url.path.startswith('/__public/'):
        _, _, tier, asset = request.url.path.split('/', 3)
        item = public_originals.get((tier + '.chatshare.tv', '/' + asset)) if tier in ('free', 'plus', 'pro') else None
        if item is None:
            return Response('Unrecorded public asset', status_code=404)
        body, content_type = item
        return public_response(body, {'content-type': content_type, 'cache-control': 'public, max-age=2592000'},
                               request.headers.get('accept-encoding', ''))
    kind = request.cookies.get('perf_case', 'home')
    if request.url.path.startswith('/__case/'):
        kind = request.url.path.rsplit('/', 1)[1]
        response = Response(status_code=302, headers={'location': '/dashboard' if kind == 'dashboard' else '/'})
        response.set_cookie('perf_case', kind)
        return response
    fixture = fixtures.get(kind, {})
    key = (request.method, request.url.path, request.url.query)
    row = fixture.get(key) or shared_assets.get(key)
    if row is None:
        # Queries contain random telemetry IDs; use path-only match only when
        # the capture has a single variant. Never synthesize successful payloads.
        choices = [value for (method,path,_),value in fixture.items() if method == key[0] and path == key[1]]
        if len(choices) == 1:
            row = choices[0]
    if row is None:
        return Response('Unrecorded fixture endpoint', status_code=404)
    headers = {**row.get('headers', {}), 'content-type': row['type'], 'x-fixture-path': request.url.path}
    static = bool(re.match(r'^/(?:cdn/)?assets/|^/website-assets/', request.url.path))
    headers['cache-control'] = 'public, max-age=2592000' if static else 'no-store'
    if row['status'] != 200:
        return Response(row['body'], status_code=row['status'], headers=headers)
    if args.candidate and static:
        return public_response(row['body'], headers, request.headers.get('accept-encoding', ''))
    return baseline(row['body'], headers, request.headers.get('accept-encoding', ''))

app = Starlette(routes=[Route('/{path:path}', endpoint, methods=['GET','POST','PUT','DELETE'])])
uvicorn.run(app, host='127.0.0.1', port=args.port, log_level='warning', access_log=False)
