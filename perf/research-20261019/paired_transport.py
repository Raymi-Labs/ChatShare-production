"""AB real-socket starvation benchmark; not public browser/UI latency.

Run from mirror-mvp: PYTHONPATH=.:tests <venv-python> ../perf/.../paired_transport.py
"""
import asyncio
import json
import math
import subprocess
import time
import types
from pathlib import Path
import sys

from mirror.config import Settings
from mirror.upstream import Gate
from test_research_transport_performance import delayed_telemetry


baseline = types.ModuleType('mirror._research_baseline')
exec(compile(subprocess.check_output(['git', 'show',
    '4764513a:mirror-mvp/mirror/upstream.py']), 'baseline-upstream.py', 'exec'),
    baseline.__dict__)


async def sample(gate_class):
    async with delayed_telemetry() as (origin, started, release, seen):
        gate = gate_class(Settings(upstream_origin=origin, proxy=None, cookies={},
                                  user_agent='synthetic-test', originator=''))

        async def fetch(path):
            response = await gate.open(method='GET', url=origin + path,
                                       headers={}, body=b'')
            return await response.read()

        noise = [asyncio.create_task(fetch('/ces/v1/rgstr')) for _ in range(10)]
        timer = None
        try:
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.sleep(.05)
            timer = asyncio.get_running_loop().call_later(.3, release.set)
            start = time.perf_counter()
            content = await fetch('/backend-api/ecosystem/widget')
            elapsed = (time.perf_counter() - start) * 1000
            assert content == b'{}'
            return {'widget_ms': elapsed, 'noise_released': release.is_set(),
                    'core_before_release': not release.is_set()}
        finally:
            if timer is not None:
                timer.cancel()
            release.set()
            await asyncio.gather(*noise, return_exceptions=True)
            await gate.aclose()
            assert gate._leases == 0


async def main():
    raw = {'baseline': [], 'candidate': []}
    for index in range(10):
        for name, cls in [('baseline', baseline.Gate), ('candidate', Gate)]:
            result = await sample(cls)
            raw[name].append(result)
            print(json.dumps({'pair': index, 'version': name, **result}), flush=True)
    summary = {}
    for name, rows in raw.items():
        values = sorted(row['widget_ms'] for row in rows)
        summary[name] = {f'p{p}': values[math.ceil(len(values) * p / 100) - 1]
                         for p in (50, 75, 95)}
    print(json.dumps({'summary': summary, 'n_pairs': 10}), flush=True)
    if len(sys.argv) == 2:
        destination = Path(sys.argv[1])
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps({'raw': raw, 'summary': summary,
            'n_pairs': 10, 'baseline': '4764513a',
            'scope': 'local TCP transport only; no visible widget proof'}, indent=2))
    assert all(row['core_before_release'] for row in raw['candidate'])
    assert summary['candidate']['p75'] < summary['baseline']['p75'] / 2


asyncio.run(main())
