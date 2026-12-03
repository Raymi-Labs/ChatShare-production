"""Byte-for-byte golden check using private recorded public assets, no page secrets emitted."""
import gzip
import json
import sys
import time
from pathlib import Path

import brotli

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from gateway.public_encoding import public_response

result = {}
for directory in Path('perf/artifacts/capture').iterdir():
    rows = json.loads((directory/'index.json').read_text())
    seen = set()
    counts = {'assets':0, 'identity':0, 'baseline_transfer':0, 'candidate_transfer':0, 'compress_ms':0}
    for row in rows:
        if row['url'] in seen or not any(t in row['type'] for t in ('javascript','css','svg','wasm')):
            continue
        seen.add(row['url'])
        body = (directory/row['file']).read_bytes()
        headers = {'content-type':row['type'], 'cache-control':'public,max-age=2592000'}
        start = time.perf_counter()
        response = public_response(body, headers, 'br, gzip')
        counts['compress_ms'] += round(1000*(time.perf_counter()-start),3)
        assert (brotli.decompress(response.body) if response.headers.get('content-encoding')=='br' else response.body) == body
        zipped = public_response(body, headers, 'gzip')
        assert (gzip.decompress(zipped.body) if zipped.headers.get('content-encoding')=='gzip' else zipped.body) == body
        assert public_response(body, headers, 'identity').body == body
        counts['assets'] += 1
        counts['identity'] += len(body)
        counts['baseline_transfer'] += len(body) if '/website-assets/' in row['url'] or len(body)<1024 else len(gzip.compress(body,compresslevel=5,mtime=0))
        counts['candidate_transfer'] += len(response.body)
    result[directory.name] = counts
Path('perf/artifacts/golden.json').write_text(json.dumps(result,indent=2))
print(json.dumps(result,indent=2))
