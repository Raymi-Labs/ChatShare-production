"""Append-only audit store: SQLite, enforced by triggers, chained by SHA-256.

Decisions (2026-11-02): audit is a separate SQLite file, append-only, kept one
year, no offsite copy yet, one local snapshot per day.

* ``UPDATE`` and ``DELETE`` on ``audit_log`` are rejected by triggers, so a bug
  or a careless script cannot rewrite history through SQL.
* Each row stores ``prev_hash`` and ``row_hash = sha256(prev_hash || canonical
  row)``. ``verify()`` recomputes the chain. What it catches, and what it does
  not (reproduced 2026-11-03, logging v2 readiness review): a row edited or a
  middle row deleted *without* recomputing the later hashes is caught. Deleting
  the last row(s), or editing a row and recomputing every later hash, is NOT
  caught: the chain has no outside anchor, so anyone who can write the file
  can rewrite its tail consistently. Catching that needs the chain head
  (last id + row_hash) kept somewhere this host cannot rewrite; not done yet.
* Retention: rows older than one year are moved out by ``rotate_year()``, which
  writes the expired rows to a dated archive file *first*, records the cut
  (first kept id and its prev_hash) in ``audit_epochs``, and only then deletes
  them with the trigger temporarily dropped inside the same transaction. The
  chain stays verifiable from the epoch record.
* ``snapshot()`` uses the SQLite backup API (consistent while in use) and keeps
  the newest ``keep`` daily files.

What is audited: orders, payments, refunds, entitlements, seat assignments,
account switches, logins, password resets and admin actions — see ``ACTIONS``.
Never stored: passwords, codes, tokens, cookies, request bodies.

This file is copied verbatim into each package that writes audit rows.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

GENESIS = "0" * 64
YEAR = 365 * 86400
ACTIONS = frozenset({
    "order.created", "order.cancelled", "order.status", "payment.received", "refund.recorded",
    "entitlement.granted", "entitlement.renewed", "entitlement.compensated", "entitlement.expired",
    "seat.assigned", "seat.released", "account.switched",
    "login.succeeded", "login.failed", "logout", "password.reset",
    "admin.action",
})
FORBIDDEN_KEYS = ("password", "code", "token", "cookie", "secret", "authorization", "session")

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at INTEGER NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  object_type TEXT NOT NULL,
  object_id TEXT NOT NULL,
  request_id TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '{}',
  prev_hash TEXT NOT NULL,
  row_hash TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS audit_object ON audit_log(object_type, object_id, id);
CREATE INDEX IF NOT EXISTS audit_request ON audit_log(request_id);
CREATE INDEX IF NOT EXISTS audit_at ON audit_log(at);
CREATE TABLE IF NOT EXISTS audit_epochs(
  cut_at INTEGER NOT NULL,
  first_kept_id INTEGER NOT NULL,
  first_kept_prev_hash TEXT NOT NULL,
  archive TEXT NOT NULL,
  archived_rows INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_epochs_no_update BEFORE UPDATE ON audit_epochs
BEGIN SELECT RAISE(ABORT, 'audit_epochs is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_epochs_no_delete BEFORE DELETE ON audit_epochs
BEGIN SELECT RAISE(ABORT, 'audit_epochs is append-only'); END;
"""


class AuditError(Exception):
    pass


def connect(path: str | os.PathLike) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    return conn


def _canonical(at, actor, action, object_type, object_id, request_id, detail) -> bytes:
    return json.dumps([at, actor, action, object_type, object_id, request_id, detail],
                      ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def _hash(prev: str, payload: bytes) -> str:
    return hashlib.sha256(prev.encode() + b"\n" + payload).hexdigest()


def _check_detail(detail: dict) -> str:
    if not isinstance(detail, dict):
        raise AuditError("detail must be a dict")
    for key in detail:
        if any(bad in str(key).lower() for bad in FORBIDDEN_KEYS):
            raise AuditError(f"detail key not allowed in audit: {key}")
    return json.dumps(detail, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def append(conn: sqlite3.Connection, *, actor: str, action: str, object_type: str, object_id: str,
           request_id: str = "", detail: dict | None = None, at: int | None = None) -> int:
    if action not in ACTIONS:
        raise AuditError(f"unknown audit action: {action}")
    at = int(time.time()) if at is None else int(at)
    detail_json = _check_detail(detail or {})
    row = (at, str(actor)[:200], action, str(object_type)[:40], str(object_id)[:200], str(request_id)[:64], detail_json)
    conn.execute("BEGIN IMMEDIATE")
    try:
        last = conn.execute("SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        if last is None:
            epoch = conn.execute("SELECT first_kept_prev_hash FROM audit_epochs ORDER BY rowid DESC LIMIT 1").fetchone()
            prev = epoch[0] if epoch else GENESIS
        else:
            prev = last[0]
        digest = _hash(prev, _canonical(*row))
        cur = conn.execute(
            "INSERT INTO audit_log(at,actor,action,object_type,object_id,request_id,detail,prev_hash,row_hash)"
            " VALUES (?,?,?,?,?,?,?,?,?)", (*row, prev, digest))
        conn.execute("COMMIT")
        return int(cur.lastrowid)
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def verify(conn: sqlite3.Connection) -> dict:
    """Recompute the chain. Returns {'ok', 'rows', 'first_bad_id'}."""
    epoch = conn.execute("SELECT first_kept_id, first_kept_prev_hash FROM audit_epochs ORDER BY rowid DESC LIMIT 1").fetchone()
    expected_prev = epoch[1] if epoch else GENESIS
    count = 0
    for r in conn.execute("SELECT * FROM audit_log ORDER BY id"):
        count += 1
        payload = _canonical(r["at"], r["actor"], r["action"], r["object_type"], r["object_id"], r["request_id"], r["detail"])
        if r["prev_hash"] != expected_prev or r["row_hash"] != _hash(r["prev_hash"], payload):
            return {"ok": False, "rows": count, "first_bad_id": r["id"]}
        expected_prev = r["row_hash"]
    return {"ok": True, "rows": count, "first_bad_id": None}


def rotate_year(conn: sqlite3.Connection, archive_dir: str | os.PathLike, now: int | None = None) -> int:
    """Archive and remove rows older than one year. Returns rows moved."""
    now = int(time.time()) if now is None else int(now)
    cutoff = now - YEAR
    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn.execute("BEGIN IMMEDIATE")
    try:
        old = conn.execute("SELECT * FROM audit_log WHERE at<? ORDER BY id", (cutoff,)).fetchall()
        if not old:
            conn.execute("ROLLBACK")
            return 0
        first_kept = conn.execute("SELECT id, prev_hash FROM audit_log WHERE at>=? ORDER BY id LIMIT 1", (cutoff,)).fetchone()
        last_old = old[-1]
        archive = archive_dir / f"audit-archive-{time.strftime('%Y%m%d', time.gmtime(now))}-{old[0]['id']}-{last_old['id']}.jsonl"
        with open(archive, "x", encoding="utf-8") as f:
            for r in old:
                f.write(json.dumps(dict(r), ensure_ascii=False, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(archive, 0o600)
        conn.execute("INSERT INTO audit_epochs VALUES (?,?,?,?,?)", (
            now, first_kept["id"] if first_kept else last_old["id"] + 1,
            first_kept["prev_hash"] if first_kept else last_old["row_hash"], archive.name, len(old)))
        conn.execute("DROP TRIGGER audit_no_delete")
        conn.execute("DELETE FROM audit_log WHERE at<?", (cutoff,))
        conn.execute("CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit_log "
                     "BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END")
        conn.execute("COMMIT")
        return len(old)
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def snapshot(conn: sqlite3.Connection, directory: str | os.PathLike, keep: int = 14, now: int | None = None) -> Path:
    """Consistent daily copy via the backup API; keeps the newest ``keep`` files."""
    now = int(time.time()) if now is None else int(now)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / f"audit-{time.strftime('%Y%m%d', time.gmtime(now))}.sqlite3"
    tmp = target.with_suffix(".tmp")
    if tmp.exists():
        tmp.unlink()
    dst = sqlite3.connect(str(tmp))
    try:
        conn.backup(dst)
    finally:
        dst.close()
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    snaps = sorted(directory.glob("audit-????????.sqlite3"))
    for old in snaps[:-keep] if keep > 0 else []:
        old.unlink()
    return target
