"""Bounded FULL-synchronous outbox. Only acknowledged IDs are removed."""

import json
import os
import sqlite3
import threading
import uuid
from pathlib import Path


class Buffer:
    def __init__(self, path, limit=10000):
        self.path = Path(path)
        self.limit = limit
        self.lock = threading.Lock()
        self._connection = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, payload TEXT NOT NULL, span INTEGER NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, n INTEGER NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            c.execute(
                "INSERT OR IGNORE INTO metadata VALUES (?,?)",
                ("producer_id", uuid.uuid4().hex),
            )
            self.producer_id = c.execute(
                "SELECT value FROM metadata WHERE name='producer_id'"
            ).fetchone()[0]
            # Transactional totals stay exact for other Buffer/legacy writers too.
            c.execute("CREATE TABLE IF NOT EXISTS usage (id INTEGER PRIMARY KEY CHECK(id=1), n INTEGER NOT NULL, bytes INTEGER NOT NULL)")
            c.execute("INSERT OR IGNORE INTO usage SELECT 1,count(*),COALESCE(sum(length(CAST(payload AS BLOB))),0) FROM pending")
            c.execute("CREATE TRIGGER IF NOT EXISTS pending_added AFTER INSERT ON pending BEGIN UPDATE usage SET n=n+1,bytes=bytes+length(CAST(new.payload AS BLOB)) WHERE id=1; END")
            c.execute("CREATE TRIGGER IF NOT EXISTS pending_removed AFTER DELETE ON pending BEGIN UPDATE usage SET n=n-1,bytes=bytes-length(CAST(old.payload AS BLOB)) WHERE id=1; END")
            c.execute("CREATE TRIGGER IF NOT EXISTS pending_changed AFTER UPDATE OF payload ON pending BEGIN UPDATE usage SET bytes=bytes-length(CAST(old.payload AS BLOB))+length(CAST(new.payload AS BLOB)) WHERE id=1; END")
        os.chmod(self.path, 0o600)

    def connect(self):
        from contextlib import contextmanager

        @contextmanager
        def connection():
            with self.lock:
                if self._connection is None:
                    c = sqlite3.connect(self.path, timeout=0.1, check_same_thread=False)
                    try:
                        c.execute("PRAGMA journal_mode=WAL")
                        c.execute("PRAGMA synchronous=FULL")
                    except BaseException:
                        c.close()
                        raise
                    self._connection = c
                # Closing the last WAL connection checkpoints every operation.
                # Reuse one locked connection while retaining FULL commits.
                with self._connection:
                    yield self._connection

        return connection()

    def close(self):
        with self.lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def append(self, item):
        row, span = item
        payload = json.dumps(row)
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            n, size = c.execute("SELECT n,bytes FROM usage WHERE id=1").fetchone()
            if n >= self.limit or size + len(payload.encode()) > int(
                os.environ.get("LOG_BUFFER_BYTES", 64 * 1024**2)
            ):
                raise BufferError("log buffer full")
            c.execute(
                "INSERT INTO pending VALUES (?,?,?)",
                (uuid.uuid4().hex, payload, int(span)),
            )

    def note(self, name, n=1):
        with self.connect() as c:
            c.execute(
                "INSERT INTO counters VALUES (?,?) ON CONFLICT(name) DO UPDATE SET n=n+excluded.n",
                (name, n),
            )

    def status(self):
        with self.connect() as c:
            counters = dict(c.execute("SELECT name,n FROM counters"))
        return dict(backlog=len(self), bytes=self.bytes(), **counters)

    def batch(self):
        with self.connect() as c:
            return [
                (i, json.loads(r), bool(s))
                for i, r, s in c.execute(
                    "SELECT id,payload,span FROM pending ORDER BY rowid LIMIT 100"
                )
            ]

    def ack(self, ids):
        with self.connect() as c:
            c.executemany("DELETE FROM pending WHERE id=?", [(i,) for i in ids])

    def __len__(self):
        with self.connect() as c:
            return c.execute("SELECT n FROM usage WHERE id=1").fetchone()[0]

    def __iter__(self):
        return iter((r, s) for _, r, s in self.batch())

    def bytes(self):
        paths = {Path(str(self.path) + suffix) for suffix in ("", "-wal", "-shm")}
        for extra in os.environ.get("LOG_ACCOUNT_PATHS", "").split(os.pathsep):
            if extra:
                path = Path(extra)
                paths.update(
                    p for p in path.rglob("*") if p.is_file()
                ) if path.is_dir() else paths.add(path)
        return sum(p.stat().st_size for p in paths if p.is_file())
