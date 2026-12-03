"""数据库访问。

两条硬规矩，都是上一版在生产上量出来的，不是风格偏好。

**一、所有数据库操作放到线程里跑。** 一个进程只有一条事件循环；同步 I/O 卡住它，
所有用户一起等。SQLite 的驱动是同步的，所以每次调用都过 `asyncio.to_thread`。

**二、写事务一律 `BEGIN IMMEDIATE`。** SQLite 的「读事务中途升级为写」不会排队等待，
它直接返回 `SQLITE_BUSY`。先拿写锁就没有这个问题。`sqlite3` 默认的隐式事务
正是前一种，所以这里关掉它自己管（`isolation_level=None`）。

读写分开：WAL 下读不阻塞写，所以读用各线程自己的连接；写用一把进程内锁串行化，
因为只有一个写者时根本不会有锁竞争。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from . import clock

T = TypeVar("T")

log = logging.getLogger("carpool.db")

_MIGRATIONS = Path(__file__).with_name("migrations")

# 迁移文件开头的指令。现在只有一条：临时关掉外键约束。
#
# SQLite 改不了已有的 CHECK 约束，只能重建整张表，而重建期间子表里的
# 外键指向一张正要被删掉的表——不关掉约束，那些表根本删不掉。
# `PRAGMA foreign_keys` 在事务里是空操作，所以它必须在事务外执行，
# 于是它不能写成一条普通的 SQL 语句，得由跑迁移的这层来读。
_FK_DIRECTIVE = "-- migrate:foreign_keys=off"

# 拿不到锁时等多久再报错。写者只有一个，正常不会用到；
# 它防的是「某个写事务异常地长」这种意外。
BUSY_TIMEOUT_MS = 5000

# SQLite 的变量上限约 999，批量查询要切片。
CHUNK = 400


def _checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _statements(text: str) -> list[str]:
    """一份迁移里的 SQL 语句，按分号切开。

    `executescript` 在跑之前会先提交一次，把外面的事务切掉——那样一份迁移
    就不再是原子的了。所以这里自己切，而且要按引号状态切：注释里可以出现
    分号，字符串字面量里也可以（`DEFAULT 'a;b'`），两者都不该把一条语句切开。
    """
    out: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                # 两个同种引号连着是转义（SQLite 的写法），不算结束。
                if i + 1 < len(text) and text[i + 1] == quote:
                    buf.append(text[i + 1]); i += 2; continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch; buf.append(ch); i += 1; continue
        if ch == "-" and text[i:i + 2] == "--":
            nl = text.find("\n", i)
            i = len(text) if nl < 0 else nl
            continue
        if ch == ";":
            piece = "".join(buf).strip()
            if not piece or sqlite3.complete_statement(piece + ";"):
                if piece:
                    out.append(piece)
                buf = []
            else:
                # Trigger bodies contain semicolons before their final END.
                buf.append(";")
            i += 1; continue
        buf.append(ch); i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


_AUDIT_PENDING: dict[int, list[dict]] = {}


def queue_audit(conn, **row) -> None:
    """Queue a logging-v2 audit row; written after this transaction commits.

    Outside a ``Db.write()`` transaction the row is dropped deliberately: an
    audit fact must correspond to a committed state change.
    """
    pending = _AUDIT_PENDING.get(id(conn))
    if pending is not None:
        pending.append(row)


def _flush_audit(db_path, rows) -> None:
    import logging

    from . import auditlog, requestctx_bridge
    try:
        conn = auditlog.connect(Path(db_path).with_name("audit.sqlite3"))
        try:
            for row in rows:
                row.setdefault("request_id", requestctx_bridge.current())
                auditlog.append(conn, **row)
        finally:
            conn.close()
    except Exception as exc:  # never undo or block the committed business change
        logging.getLogger("mirror_control").error("audit_append_failed type=%s", type(exc).__name__)


class Db:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # **可重入**，这是有意的：写事务里再开一个写事务是一个错误，
        # 而不重入的锁会让这个错误表现为**永久卡住**——没有报错、没有堆栈，
        # 只有一个不再响应的进程。实测踩过：测试里在 `write_now` 的 lambda
        # 内部又调了一次 `write_now`，整个套件就停在那里了。
        #
        # 可重入之后，同一个线程第二次进来会在 `BEGIN IMMEDIATE` 处拿到
        # `cannot start a transaction within a transaction` —— 一条能直接
        # 指出「哪两层撞上了」的报错。不同线程之间照样互斥。
        self._write_lock = threading.RLock()
        self._local = threading.local()

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000,
                               isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        # NORMAL 而不是 FULL：WAL 下 NORMAL 仍然保证崩溃不坏库，
        # 只是最后几个事务可能丢。订单的权威记录在支付渠道那边，
        # 丢掉最后一秒的写入可以从回调重放，而每次写都等 fsync 会让
        # 下单明显变慢。
        conn.execute("PRAGMA synchronous=NORMAL")
        self._local.conn = conn
        return conn

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """一个写事务。拿进程锁 + `BEGIN IMMEDIATE`。"""
        with self._write_lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            pending: list[dict] = []
            _AUDIT_PENDING[id(conn)] = pending
            try:
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
            finally:
                _AUDIT_PENDING.pop(id(conn), None)
            # Logging v2: audit rows queued inside the transaction are appended
            # to the separate append-only file only after the commit succeeded.
            if pending:
                _flush_audit(self.path, pending)

    def read_now(self, job: Callable[[sqlite3.Connection], T]) -> T:
        """同步读。只给启动期和测试用；请求路径上走 `read`。"""
        return job(self._connect())

    def write_now(self, job: Callable[[sqlite3.Connection], T]) -> T:
        """同步写。只给启动期和测试用；请求路径上走 `run`。"""
        with self.write() as conn:
            return job(conn)

    async def read(self, job: Callable[[sqlite3.Connection], T]) -> T:
        return await asyncio.to_thread(self.read_now, job)

    async def run(self, job: Callable[[sqlite3.Connection], T]) -> T:
        """一个写事务，在线程里。"""
        return await asyncio.to_thread(self.write_now, job)

    def migrate(self) -> None:
        """把还没跑过的迁移按序号跑一遍，每个只跑一次。

        台账是 `schema_migrations`。**每个迁移在自己的事务里**：要么整份生效，
        要么一点都不生效——一份只跑了一半的迁移，比没跑更糟，因为它会被记成
        已跑过，而库里少了几张表。

        不走 `write()`：`executescript` 会先隐式提交掉当前事务，于是外层的
        `COMMIT` 无事可提。语句是这里自己切开的（见 `_statements`），
        就是为了让每份迁移都待在它自己的事务里。
        """
        with self._write_lock:
            conn = self._connect()
            conn.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                       version    INTEGER PRIMARY KEY,
                       name       TEXT NOT NULL,
                       checksum   TEXT NOT NULL DEFAULT '',
                       applied_at INTEGER NOT NULL)"""
            )
            applied = {row[0]: (row[1], row[2]) for row in conn.execute(
                "SELECT version, name, checksum FROM schema_migrations")}
            # 按**序号**排，不按文件名：字符串排序会把 `10_` 放到 `9_` 前面，
            # 而迁移之间是有先后的（第二份可能已经在用第一份建的表）。
            pending = sorted((int(p.name.split("_", 1)[0]), p)
                             for p in _MIGRATIONS.glob("*.sql"))
            for version, path in pending:
                if version in applied:
                    # **已经跑过的文件不许再改。** 不改这条，改一个字就等于
                    # 「这台机器跑了 A、那台机器跑了 B」，而两边都记着同一个
                    # 版本号——之后任何一次「按版本号推断库结构」都是错的。
                    name, checksum = applied[version]
                    if checksum and checksum != _checksum(path):
                        raise RuntimeError(
                            f"{path.name} 在应用之后被改动过（台账记的是 {name}）；"
                            "要改就新加一份迁移")
                    continue
                text = path.read_text(encoding="utf-8")
                drop_fk = _FK_DIRECTIVE in text
                if drop_fk:
                    conn.execute("PRAGMA foreign_keys=OFF")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    for statement in _statements(text):
                        conn.execute(statement)
                    conn.execute(
                        "INSERT INTO schema_migrations(version, name, checksum, applied_at)"
                        " VALUES (?,?,?,?)",
                        (version, path.name, _checksum(path), clock.now()))
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                finally:
                    if drop_fk:
                        conn.execute("PRAGMA foreign_keys=ON")
                log.info("migration %s applied", path.name)

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


def one(conn: sqlite3.Connection, sql: str, *args: Any) -> sqlite3.Row | None:
    return conn.execute(sql, args).fetchone()


def all_rows(conn: sqlite3.Connection, sql: str, *args: Any) -> list[sqlite3.Row]:
    return conn.execute(sql, args).fetchall()


def chunked(items: list[T], size: int = CHUNK) -> Iterator[list[T]]:
    for at in range(0, len(items), size):
        yield items[at:at + size]
