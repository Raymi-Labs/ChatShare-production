"""Fail closed on missing/failed samples, then compare nearest-rank p75 ceilings."""
import argparse
import json
import math
from collections import defaultdict
from pathlib import Path


def summarize(samples):
    groups = defaultdict(list)
    for sample in samples:
        groups[sample['kind']].append(sample)
    result = {}
    for kind, rows in groups.items():
        values = sorted(r['ms'] for r in rows if r['ok'])
        result[kind] = {'n': len(rows), 'ok': len(values), **{
            f'p{p}': values[math.ceil(len(values)*p/100)-1] if values else None
            for p in (50, 75, 95)}}
    return result


def check(result, ceilings):
    assert set(result) == set(ceilings), 'Missing or unexpected benchmark cases'
    for kind, row in result.items():
        assert row['n'] >= 10 and row['ok'] == row['n'], f'{kind}: incomplete/failed samples: {row}'
        assert row['p75'] <= ceilings[kind], f'{kind}: p75 regression: {row}'


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('samples', type=Path)
    parser.add_argument('--ceilings', type=Path)
    args = parser.parse_args()
    result = summarize(json.loads(args.samples.read_text())['samples'])
    print(json.dumps(result, indent=2))
    if args.ceilings:
        check(result, json.loads(args.ceilings.read_text()))
