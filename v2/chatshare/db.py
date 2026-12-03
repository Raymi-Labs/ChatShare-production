"""数据库访问。

两条硬规矩（方案 1.6）：
  1. **所有数据库操作都放到线程里跑**，绝不占用事件循环。
     一个进程只有一条流水线，同步 I/O 卡住它，所有用户一起等。
  2. **写事务一律 BEGIN IMMEDIATE**。SQLite 的「读事务中途升级为写」会直接
     返回 SQLITE_BUSY，而不是等待；先拿写锁就没这个问题。

读用独立连接（WAL 下读写不互斥），写用一把进程内锁串行化。
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, TypeVar

from chatshare import clock
from chatshare.errors import ChatShareError

T = TypeVar("T")

_SCHEMA = Path(__file__).with_name("schema.sql")
BUSY_TIMEOUT_MS = 5000


class MigrationError(ChatShareError):
    """schema 升级失败。启动时失败比带病运行好。"""


class Db:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()

    # ---------- 连接 ----------

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA synchronous=NORMAL")
        self._local.conn = conn
        with self._conns_lock:
            self._conns.append(conn)
        return conn

    def close_all(self) -> None:
        """关闭所有已开连接。测试和优雅退出用。"""
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._local = threading.local()

    # ---------- 事务 ----------

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """写事务。拿进程内写锁 + BEGIN IMMEDIATE，交出后提交或回滚。"""
        conn = self._connect()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """读。WAL 下不阻塞写，也不需要显式事务。"""
        yield self._connect()

    # ---------- 异步外壳：把同步调用挪出事件循环 ----------

    async def run_write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        def job() -> T:
            with self.write() as conn:
                return fn(conn)

        return await asyncio.to_thread(job)

    async def run_read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        def job() -> T:
            with self.read() as conn:
                return fn(conn)

        return await asyncio.to_thread(job)

    # ---------- 迁移 ----------

    def migrate(self) -> int:
        """把库升到最新 schema 版本，返回版本号。幂等。"""
        conn = self._connect()
        conn.executescript(_SCHEMA.read_text())
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        current = row["v"] if row and row["v"] is not None else 0
        if current == 0:
            with self.write() as w:
                w.execute(
                    "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                    (1, clock.now()),
                )
            return 1
        return int(current)


def rows(cur: sqlite3.Cursor) -> list[sqlite3.Row]:
    return list(cur.fetchall())


def one(cur: sqlite3.Cursor) -> sqlite3.Row | None:
    return cur.fetchone()


def scalar(cur: sqlite3.Cursor, default: Any = None) -> Any:
    row = cur.fetchone()
    return default if row is None else row[0]


def placeholders(n: int) -> str:
    return ",".join("?" * n)


def chunked(items: Iterable[Any], size: int = 400) -> Iterator[list[Any]]:
    """SQLite 变量数上限约 999，批量查询要切片。"""
    batch: list[Any] = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch
