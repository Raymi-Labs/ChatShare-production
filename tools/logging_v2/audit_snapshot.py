#!/usr/bin/env python3
"""Daily local snapshot + chain verification of a logging-v2 audit store.

Usage (as root on the host, for one audit.sqlite3):

    audit_snapshot.py /opt/.../state/audit.sqlite3 /opt/.../audit-snapshots [--keep 14] [--rotate-archive DIR]

* Verifies the hash chain first; on a broken chain it still takes the snapshot
  (evidence) but exits 2 so the timer unit shows failed.
* Snapshot uses the SQLite backup API; keeps the newest ``--keep`` files.
* ``--rotate-archive`` additionally moves rows older than one year to a dated
  JSONL archive (decided retention: 1 year). No offsite copy (decided: not yet).

Prints one JSON line with counts only; never row contents.
"""
import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "site"))
from chatshare_site import auditlog  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("database")
    p.add_argument("snapshots")
    p.add_argument("--keep", type=int, default=14)
    p.add_argument("--rotate-archive", default=None)
    args = p.parse_args(argv)
    if not Path(args.database).exists():
        print(json.dumps({"status": "missing", "database": args.database}))
        return 1
    conn = auditlog.connect(args.database)
    try:
        result = auditlog.verify(conn)
        moved = auditlog.rotate_year(conn, args.rotate_archive) if args.rotate_archive and result["ok"] else 0
        snap = auditlog.snapshot(conn, args.snapshots, keep=args.keep)
    finally:
        conn.close()
    print(json.dumps({"status": "ok" if result["ok"] else "chain_broken", "rows": result["rows"],
                      "first_bad_id": result["first_bad_id"], "rotated": moved, "snapshot": snap.name}))
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
