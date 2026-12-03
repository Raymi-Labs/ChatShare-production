#!/usr/bin/env python3
"""Preview or apply the approved catalog without importing app config/secrets."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import launch_pricing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--expected-fingerprint')
    args = parser.parse_args()
    if args.apply and not args.expected_fingerprint:
        parser.error('--apply requires the fingerprint returned by preview')
    with sqlite3.connect(args.db.resolve().as_uri() + ('?mode=rw' if args.apply else '?mode=ro'), uri=True) as conn:
        if args.apply:
            result = launch_pricing.apply(conn, expected_fingerprint=args.expected_fingerprint)
        else:
            result = {'fingerprint': launch_pricing.fingerprint(conn), 'current': launch_pricing.snapshot(conn),
                      'proposed': launch_pricing.offers(), 'orders_changed': False}
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
