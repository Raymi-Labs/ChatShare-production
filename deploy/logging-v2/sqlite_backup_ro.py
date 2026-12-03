#!/usr/bin/env python3
"""Online backup of a live SQLite database without the sqlite3 CLI (OVH has none).

    python3 -I sqlite_backup_ro.py <source.sqlite3> <new_dir>/<name>.sqlite3

* The source is opened `mode=ro`: the backup never takes a write lock on production.
* The destination directory must not exist yet; it is created 0700 and the copy is 0600.
  Use a directory *next to* the release_dir: `release_swap.py apply` creates release_dir
  itself with exist_ok=False and refuses when it already exists.
* After the copy, `PRAGMA quick_check` runs on the copy. Any failure exits non-zero, so a
  wrapper running under `set -e` stops before `apply`.
Prints only counts and sizes.
"""
import os
import sqlite3
import sys


def backup(source: str, destination: str) -> dict:
    if not os.path.isfile(source):
        raise SystemExit(f"source missing: {source}")
    parent = os.path.dirname(os.path.abspath(destination))
    os.makedirs(parent, mode=0o700, exist_ok=False)
    os.chmod(parent, 0o700)
    os.close(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=10)
    try:
        out = sqlite3.connect(destination)
        try:
            src.backup(out)
            check = out.execute("PRAGMA quick_check").fetchone()[0]
            tables = out.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        finally:
            out.close()
    finally:
        src.close()
    if check != "ok":
        raise SystemExit(f"quick_check on the copy: {check}")
    return {"tables": tables, "bytes": os.path.getsize(destination), "mode": oct(os.stat(destination).st_mode & 0o777)}


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    print("backup ok " + " ".join(f"{k}={v}" for k, v in backup(sys.argv[1], sys.argv[2]).items()))
