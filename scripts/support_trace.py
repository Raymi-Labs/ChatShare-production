#!/usr/bin/env python3
"""Read-only support lookup. Stdlib only; safe to run in the deployed container."""
import argparse
import heapq
import json
from pathlib import Path
import time


def query(folder, user_id, hours=24, limit=200):
    cutoff = time.time() - hours * 3600
    def rows():
        for path in Path(folder).glob('requests-*.jsonl*'):
            try:
                with path.open() as source:
                    for line in source:
                        try:
                            item = json.loads(line)
                        except ValueError:
                            continue  # Concurrent final write / interrupted process.
                        if item.get('user_id') == user_id and item.get('ts', 0) >= cutoff:
                            yield item
            except FileNotFoundError:
                continue  # Rotation while querying.
    return sorted(heapq.nlargest(limit, rows(), key=lambda row: row['ts']), key=lambda row: row['ts'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('user_id')
    parser.add_argument('--directory', default='data/diagnostics')
    parser.add_argument('--hours', type=float, default=24)
    parser.add_argument('--limit', type=int, default=200)
    args = parser.parse_args()
    if not 0 < args.hours <= 336 or not 1 <= args.limit <= 10000:
        parser.error('hours must be 0..336; limit 1..10000')
    rows = query(args.directory, args.user_id, args.hours, args.limit)
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    if not rows:
        print('No matching retained events. Check deployment, time window and diagnostic storage.', file=__import__('sys').stderr)
