"""Publish credential-free paired summaries and fail on missing/failed cases."""
import argparse
import json
import statistics
from pathlib import Path

from ratchet import check, summarize

parser = argparse.ArgumentParser()
parser.add_argument('--record', action='store_true', help='Lower saved ceilings after a passing run')
args = parser.parse_args()
rows = json.loads(Path('perf/artifacts/paired.json').read_text())['samples']
summary = {}
for variant in ('baseline', 'candidate'):
    samples = [row for row in rows if row['variant'] == variant]
    summary[variant] = summarize(samples)
ceilings = {kind: row['p75'] for kind, row in summary['baseline'].items()}
check(summary['baseline'], ceilings)
check(summary['candidate'], ceilings)
ceiling_path = Path('perf/bench/ceilings.json')
if ceiling_path.exists():
    check(summary['candidate'], json.loads(ceiling_path.read_text()))
for kind in ceilings:
    summary['candidate'][kind]['improvement_percent'] = round(
        100 * (1 - summary['candidate'][kind]['p75'] / ceilings[kind]), 1)
    for variant in ('baseline', 'candidate'):
        samples = [row for row in rows if row['kind'] == kind and row['variant'] == variant]
        summary[variant][kind]['bytes_p50'] = round(statistics.median(row['bytes'] for row in samples))
        summary[variant][kind]['requests_p50'] = statistics.median(row['requests'] for row in samples)
Path('perf/bench/paired-summary.json').write_text(json.dumps(summary, indent=2)+'\n')
if args.record or not ceiling_path.exists():
    ceiling_path.write_text(json.dumps(
        {kind: row['p75'] for kind, row in summary['candidate'].items()}, indent=2)+'\n')
print(json.dumps(summary, indent=2))
