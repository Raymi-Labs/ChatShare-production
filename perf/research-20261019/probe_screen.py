"""Synthetic CPU attribution, NOT user-visible loading-time evidence.

Run with mirror-mvp as cwd and PYTHONPATH=. Uses no network or real secrets.
"""
import json
import time
from mirror.screen import Screener
from mirror.rewrite import rewrite_text

size = 1_380_000
script = 'const x="chatgpt.composer.x"; const y="普通研究文本";' * (size // 50)
samples = {
    'js': script,
    'descriptor': json.dumps({'html': '<script>' + script + '</script>'}),
    'js_no_needles': 'x' * size,
}
for name, body in samples.items():
    screener = Screener('synthetic-secret-never-used', 'synthetic')
    start = time.perf_counter()
    out = screener.scrub(body)
    elapsed = time.perf_counter() - start
    print(json.dumps({'name': name, 'phase': 'screen',
                      'screen_ms': elapsed * 1000}), flush=True)
    start = time.perf_counter()
    rewrite_text(out, 'https://local.example.test')
    rewrite_ms = (time.perf_counter() - start) * 1000
    print(json.dumps({'name': name, 'bytes': len(body.encode()),
                      'screen_ms': elapsed * 1000, 'rewrite_ms': rewrite_ms,
                      'unchanged': out == body}), flush=True)
