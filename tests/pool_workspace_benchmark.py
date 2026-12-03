"""Isolated synthetic snapshot/facet timings; no real inventory, no upstream I/O."""
import json
from pathlib import Path
import time

import pool_workspace_server as fixture
from gateway.admin_inventory import view
from utils import store

results = []
for count in (20, 100, 500):
    current = len(store.list_accounts())
    for i in range(current, count):
        fixture.account('scale-'+str(i), 'plus' if i % 2 else 'pro')
    samples = []
    for query in ({}, {'plan': 'plus', 'health': 'healthy'}, {'plan': 'pro', 'occupancy': 'empty'}):
        started = time.perf_counter()
        result = view(query)
        samples.append({'query': query, 'seconds': round(time.perf_counter()-started, 4), 'matched': result['total']})
    results.append({'accounts': count, 'samples': samples})
    print(json.dumps(results[-1]), flush=True)
(fixture.WORK / 'snapshot-benchmark.json').write_text(json.dumps(results, indent=2))
