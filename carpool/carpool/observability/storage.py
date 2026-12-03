"""Independent telemetry store and restart-safe, bounded delivery queue."""

import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path

from ..db import Db, _statements
from ..logging import Event, Span, Writer, write_on


class LogDb(Db):
    def __init__(self, path):
        super().__init__(path)
        self.path.touch(mode=0o600, exist_ok=True)

    def _connect(self):
        c = super()._connect()
        c.execute("PRAGMA synchronous=FULL")
        c.execute("PRAGMA busy_timeout=100")
        return c

    def initialize(self):
        def create(c):
            if c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='log_events'"
            ).fetchone():
                return
            root = Path(__file__).parents[1] / "migrations"
            for statement in _statements(
                (root / "0016_admin_v2.sql").read_text().split("CREATE TABLE jobs")[0]
            ):
                c.execute(statement)
            for statement in _statements((root / "0006_request_log.sql").read_text()):
                c.execute(statement)
            c.execute(
                "CREATE TABLE receipts (identity TEXT PRIMARY KEY, at INTEGER NOT NULL)"
            )
            c.execute(
                "CREATE TABLE export_cursor (name TEXT PRIMARY KEY, last_id INTEGER NOT NULL)"
            )

        self.write_now(create)
        os.chmod(self.path, 0o600)


def mark_dirty(c, rows):
    """Increment buckets in the same deduplicated transaction as their events.

    Recomputing an old bucket after detail expiry would erase its prior total.
    Transactional increments also cover late arrivals and missed scheduler ticks.
    """
    from .rollup import BOUNDS

    groups = {}
    for r in rows:
        if not isinstance(r, Event) or (
            r.category == "send"
            and r.event not in ("send.complete", "send.fail", "send.cancel")
        ):
            continue
        for width in (60, 3600):
            key = (width, r.at // width * width, r.source, r.category, r.error_class)
            g = groups.setdefault(key, [0, 0, 0, 0, {}])
            g[0] += 1
            g[1] += not r.ok
            g[2] += r.duration_ms
            g[3] = max(g[3], r.duration_ms)
            edge = str(next((n for n in BOUNDS if r.duration_ms <= n), "+inf"))
            g[4][edge] = g[4].get(edge, 0) + 1
    for (width, *key), g in groups.items():
        table = "log_rollup_1m" if width == 60 else "log_rollup_1h"
        old = c.execute(
            f"SELECT * FROM {table} WHERE bucket=? AND source=? AND category=? AND error_class=?",
            key,
        ).fetchone()
        if old:
            g[0] += old["n"]
            g[1] += old["fail_n"]
            g[2] += old["total_ms"]
            g[3] = max(g[3], old["max_ms"])
            for edge, n in json.loads(old["histogram"]).items():
                g[4][edge] = g[4].get(edge, 0) + n
        c.execute(
            f"INSERT OR REPLACE INTO {table} VALUES (?,?,?,?,?,?,?,?,?)",
            (*key, *g[:4], json.dumps(g[4])),
        )


class DurableWriter(Writer):
    """True from submit means a FULL-synchronous local commit, not a RAM enqueue."""

    def __init__(self, db, limit=10000):
        super().__init__(db)
        self.limit = limit
        self.spool = Db(str(db.path) + ".buffer")
        self.spool.path.touch(mode=0o600, exist_ok=True)
        self.spool.write_now(
            lambda c: c.execute(
                "CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
        )
        self.spool.write_now(
            lambda c: c.execute(
                "CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, n INTEGER NOT NULL)"
            )
        )
        self.spool.write_now(
            lambda c: c.execute(
                "CREATE TABLE IF NOT EXISTS producers (id TEXT PRIMARY KEY, at INTEGER NOT NULL, payload TEXT NOT NULL)"
            )
        )
        for name, value in self.spool.read_now(
            lambda c: c.execute("SELECT name,n FROM counters").fetchall()
        ):
            setattr(self, name, value)
        os.chmod(self.spool.path, 0o600)

    def note(self, name, n=1):
        setattr(self, name, getattr(self, name) + n)
        try:
            self.spool.write_now(
                lambda c: c.execute(
                    "INSERT INTO counters VALUES (?,?) ON CONFLICT(name) DO UPDATE SET n=n+excluded.n",
                    (name, n),
                )
            )
        except (sqlite3.Error, OSError):
            # A full/unavailable device cannot persist its own failure counter.
            # Runtime counters and stderr remain the explicit fallback evidence.
            print('{"evt":"log.counter_unavailable"}', flush=True)

    def submit(self, row):
        return self.accept([row])

    def report_source(self, identity, status):
        def save(c):
            if (
                c.execute("SELECT count(*) FROM producers").fetchone()[0] >= 1024
                and not c.execute(
                    "SELECT 1 FROM producers WHERE id=?", (identity,)
                ).fetchone()
            ):
                raise ValueError("producer limit")
            c.execute(
                "INSERT OR REPLACE INTO producers VALUES (?,?,?)",
                (identity, int(time.time()), json.dumps(status)),
            )

        self.spool.write_now(save)

    def accept(self, rows, identity=None, identities=None):
        identity = identity or uuid.uuid4().hex
        payload = json.dumps(
            [
                {
                    "span": isinstance(r, Span),
                    "row": asdict(r),
                    "identity": identities[i]
                    if identities
                    else identity + ":" + str(i),
                }
                for i, r in enumerate(rows)
            ]
        )
        try:
            status = self.status()
            if status["bytes"] + len(payload.encode()) > status["budget"]:
                self.note("rejected", len(rows))
                print('{"evt":"log.capacity_rejected"}', flush=True)
                return False

            def save(c):
                if c.execute(
                    "SELECT 1 FROM pending WHERE id=?", (identity,)
                ).fetchone():
                    return True
                queued = c.execute(
                    "SELECT count(*), COALESCE(sum(length(CAST(payload AS BLOB))),0) FROM pending"
                ).fetchone()
                if queued[0] >= self.limit or queued[1] + len(payload.encode()) > int(
                    os.environ.get("LOG_BUFFER_BYTES", 64 * 1024**2)
                ):
                    return False
                c.execute("INSERT INTO pending VALUES (?,?)", (identity, payload))
                return True

            c = self.spool._connect()
            c.execute("PRAGMA synchronous=FULL")
            c.execute("PRAGMA busy_timeout=100")
            accepted = self.spool.write_now(save)
        except (sqlite3.Error, OSError):
            self.note("failures")
            accepted = False
        if not accepted:
            self.note("rejected", len(rows))
            print(json.dumps({"evt": "log.rejected", "n": len(rows)}), flush=True)
        return accepted

    def flush(self):
        with self.flush_lock:
            batch = self.spool.read_now(
                lambda c: c.execute("SELECT * FROM pending LIMIT 100").fetchall()
            )
            if not batch:
                return

            def save(c):
                for item in batch:
                    rows = []
                    for r in json.loads(item["payload"]):
                        if c.execute(
                            "INSERT OR IGNORE INTO receipts VALUES (?,?)",
                            (r["identity"], int(time.time())),
                        ).rowcount:
                            rows.append((Span if r["span"] else Event)(**r["row"]))
                    write_on(c, rows)
                    mark_dirty(c, rows)
                    for r in rows:
                        if isinstance(r, Event) and r.event != "http.request":
                            from ..requestlog import record_on

                            record_on(
                                c,
                                r.source,
                                "http"
                                if r.source == "site" and r.category == "ingress"
                                else r.event,
                                bool(r.ok),
                                r.request_id,
                                (r.ip or r.email)
                                if r.source == "site"
                                else (r.account_id + "/" + r.seat).strip("/"),
                                r.duration_ms,
                                r.detail,
                                r.at,
                            )

            try:
                self.db.write_now(save)
                self.spool.write_now(
                    lambda c: c.executemany(
                        "DELETE FROM pending WHERE id=?", [(r["id"],) for r in batch]
                    )
                )
            except Exception:
                self.note("failures")
                raise

    def status(self):
        paths = [self.db.path, self.spool.path]
        if hasattr(self, "business_path"):
            paths.append(self.business_path)
        extra = [
            Path(p)
            for p in os.environ.get("LOG_ACCOUNT_PATHS", "").split(os.pathsep)
            if p
        ]
        files = set()
        for path in extra:
            files.update(
                p for p in path.rglob("*") if p.is_file()
            ) if path.is_dir() else files.add(path)
        for base in paths:
            files.update(Path(str(base) + suffix) for suffix in ("", "-wal", "-shm"))
        size = sum(p.stat().st_size for p in files if p.is_file())
        producers = self.spool.read_now(
            lambda c: [
                dict(id=r["id"], observed_at=r["at"], **json.loads(r["payload"]))
                for r in c.execute("SELECT * FROM producers")
            ]
        )
        local_size = size
        size += sum(p["bytes"] for p in producers)
        budget = int(os.environ.get("LOG_BUDGET_BYTES", 80_000_000_000))
        ratio = size / max(1, budget)
        return dict(
            bytes=size,
            budget=budget,
            backlog=self.spool.read_now(
                lambda c: c.execute("SELECT count(*) FROM pending").fetchone()[0]
            ),
            failures=self.failures,
            rejected=self.rejected,
            accounting_paths=len(files),
            external_paths_configured=bool(extra),
            local_bytes=local_size,
            producers=producers,
            capacity="critical"
            if ratio >= float(os.environ.get("LOG_CRITICAL_RATIO", ".85"))
            else "warning"
            if ratio >= float(os.environ.get("LOG_WARNING_RATIO", ".70"))
            else "ok",
        )

    def _run(self):
        try:
            while not self.stop.wait(0.2):
                try:
                    self.flush()
                    self.emit_committed()
                except Exception:
                    print('{"evt":"log.write_failed"}', flush=True)
        finally:
            self.spool.close()
            self.db.close()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=6)
        try:
            self.flush()
        finally:
            self.spool.close()


_stores = {}
_lock = threading.RLock()


def store_for(db):
    key = str(db.path)
    with _lock:
        if key not in _stores:
            store = LogDb(key + ".telemetry")
            store.initialize()
            _stores[key] = DurableWriter(store)
            _stores[key].business_path = db.path
        return _stores[key]


def export_on(conn, writer):
    """Only committed business rows are visible on this separate read connection.

    Copy and cursor advance commit together in the destination; original rows stay put.
    """
    for table in ("log_events", "log_spans", "request_log"):
        while True:
            cursor = writer.db.read_now(
                lambda c: c.execute(
                    "SELECT last_id FROM export_cursor WHERE name=?", (table,)
                ).fetchone()
            )
            rows = conn.execute(
                f"SELECT * FROM main.{table} WHERE id>? ORDER BY id LIMIT 200",
                (cursor[0] if cursor else 0,),
            ).fetchall()
            if not rows:
                break

            def copy(c):
                # Concurrent exports recheck the durable cursor inside the write transaction.
                current = c.execute(
                    "SELECT last_id FROM export_cursor WHERE name=?", (table,)
                ).fetchone()
                fresh = [r for r in rows if r["id"] > (current[0] if current else 0)]
                for r in fresh:
                    values = dict(r)
                    del values["id"]
                    c.execute(
                        f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
                        tuple(values.values()),
                    )
                    if table == "log_events":
                        mark_dirty(c, [Event(**values)])
                if fresh:
                    c.execute(
                        "INSERT OR REPLACE INTO export_cursor VALUES (?,?)",
                        (table, fresh[-1]["id"]),
                    )

            writer.db.write_now(copy)


def query_connection(conn):
    if conn.in_transaction:
        # A read/export adapter must never export an uncommitted audit.
        return conn
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    with _lock:
        writer = _stores.get(path)
    if writer is None:
        return conn
    export_on(conn, writer)
    writer.flush()
    return writer.db._connect()
