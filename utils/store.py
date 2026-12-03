"""Account-domain SQLite store (fleet / 车队管理).

This module is the durable source of truth for the account domain. It replaces the
scattered JSON files (token.txt / seed_map.json / conversation_map.json /
refresh_map.json / fp_map.json / routing_config.json) with a single SQLite database,
while keeping the in-memory ``utils.globals`` structures as a write-through cache.

Design notes (mirroring the persistence-boundary swap decision):
  - ``utils.globals`` keeps its existing in-memory names (``token_list``,
    ``seed_map``, ``conversation_map``, ``refresh_map``, ``fp_map``,
    ``routing_config``, ``error_token_list``). This module only swaps *where* those
    structures are persisted: JSON files -> SQLite.
  - Antiban / wss / harvester states stay in their own JSON files (orthogonal
    subsystems, not part of the account domain).
  - Connection pattern copied from ``chatgpt/session_sticky.py`` (WAL +
    synchronous=NORMAL + busy_timeout + a write lock).

This module must NOT import ``utils.globals`` (globals imports us); DAO primitives
are kept pure and the persist helpers in globals.py call these.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import closing, nullcontext, contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterable, List, Optional

from utils import configs
from utils.Logger import logger
from utils.token_type import detect_token_type

DATA_FOLDER = "data"

_DB_PATH = getattr(configs, "fleet_db_path", None) or os.path.join(DATA_FOLDER, "chat2api.db")


class StoreError(Exception):
    """A read failed at the storage layer (locked / corrupt / disk full).

    Read helpers normally swallow errors and return an empty result, which is fine
    for rendering a page but dangerous for authorization: "query failed" would be
    indistinguishable from "no such row", and the two imply opposite decisions.
    Callers that authorize pass ``strict=True`` and handle this explicitly.
    """

_INITIALIZED = False
_INIT_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()

# Allowed columns for dynamic partial upserts (whitelist guards against typos).
ACCOUNT_COLUMNS = {
    "token", "token_type", "plan_type", "real_email", "nickname", "status",
    "proxy_name", "proxy_url", "group_name", "impersonate", "user_agent", "note",
    "refresh_info", "fingerprint", "last_health_check", "created_at", "updated_at",
}


def _db_path() -> str:
    return _DB_PATH


def _connect() -> sqlite3.Connection:
    path = _db_path()
    parent = os.path.dirname(path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=3000")
    return conn


def init_db() -> None:
    """Create schema if missing. Idempotent."""
    global _INITIALIZED
    with _INIT_LOCK:
        if _INITIALIZED:
            return
        try:
            with _connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS accounts (
                        token             TEXT PRIMARY KEY,
                        token_type        TEXT,
                        plan_type         TEXT,
                        real_email        TEXT,
                        nickname          TEXT,
                        status            TEXT NOT NULL DEFAULT 'healthy',
                        proxy_name        TEXT,
                        proxy_url         TEXT,
                        group_name        TEXT,
                        impersonate       TEXT,
                        user_agent        TEXT,
                        note              TEXT,
                        refresh_info      TEXT,
                        fingerprint       TEXT,
                        last_health_check INTEGER,
                        created_at        INTEGER,
                        updated_at        INTEGER
                    );

                    CREATE TABLE IF NOT EXISTS users (
                        seed            TEXT PRIMARY KEY,
                        plan_type       TEXT,
                        current_account TEXT,
                        status          TEXT NOT NULL DEFAULT 'active',
                        created_at      INTEGER,
                        updated_at      INTEGER
                    );

                    CREATE TABLE IF NOT EXISTS conversations (
                        conv_id     TEXT PRIMARY KEY,
                        seed        TEXT NOT NULL,
                        account     TEXT,
                        title       TEXT,
                        create_time TEXT,
                        update_time TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_conv_seed ON conversations(seed);

                    CREATE TABLE IF NOT EXISTS usage_events (
                        id         INTEGER PRIMARY KEY AUTOINCREMENT,
                        seed       TEXT,
                        account    TEXT,
                        kind       TEXT,
                        created_at INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS idx_usage_seed ON usage_events(seed, created_at);
                    CREATE INDEX IF NOT EXISTS idx_usage_account ON usage_events(account, created_at);

                    CREATE TABLE IF NOT EXISTS proxy_observations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        digest TEXT NOT NULL,
                        at REAL NOT NULL,
                        sample TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_proxy_observations ON proxy_observations(digest,at);
                    CREATE INDEX IF NOT EXISTS idx_proxy_observations_time ON proxy_observations(at);

                    CREATE TABLE IF NOT EXISTS proxies (
                        name       TEXT PRIMARY KEY,
                        proxy_url  TEXT NOT NULL,
                        group_size INTEGER DEFAULT 25,
                        created_at INTEGER
                    );

                    CREATE TABLE IF NOT EXISTS user_auth (
                        email         TEXT PRIMARY KEY,
                        password_hash TEXT,
                        seed          TEXT,
                        tier_id       TEXT,
                        status        TEXT NOT NULL DEFAULT 'active',
                        pw_version    INTEGER NOT NULL DEFAULT 1,
                        created_at    INTEGER,
                        updated_at    INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS idx_user_auth_seed ON user_auth(seed);

                    CREATE TABLE IF NOT EXISTS orders (
                        order_id   TEXT PRIMARY KEY,
                        email      TEXT,
                        tier_id    TEXT,
                        amount     TEXT,
                        status     TEXT NOT NULL DEFAULT 'pending',
                        expires_at INTEGER,
                        created_at INTEGER,
                        updated_at INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS idx_orders_email ON orders(email);

                    CREATE TABLE IF NOT EXISTS trial_grants (
                        email      TEXT PRIMARY KEY,
                        seed       TEXT,
                        tier       TEXT NOT NULL,
                        total      INTEGER NOT NULL,
                        used       INTEGER NOT NULL DEFAULT 0,
                        created_at INTEGER,
                        updated_at INTEGER
                    );

                    CREATE TABLE IF NOT EXISTS trial_windows (
                        email TEXT PRIMARY KEY, seed TEXT NOT NULL,
                        started_at INTEGER, expires_at INTEGER
                    );

                    CREATE TABLE IF NOT EXISTS trial_reservations (
                        res_id      TEXT PRIMARY KEY,
                        email       TEXT NOT NULL,
                        seed        TEXT,
                        status      TEXT NOT NULL DEFAULT 'reserved',
                        instance_id TEXT,
                        created_at  INTEGER,
                        updated_at  INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS idx_trial_res_email
                        ON trial_reservations(email, status);

                    CREATE TABLE IF NOT EXISTS email_tokens (
                        token      TEXT PRIMARY KEY,
                        email      TEXT NOT NULL,
                        kind       TEXT NOT NULL,
                        expires_at INTEGER,
                        used       INTEGER NOT NULL DEFAULT 0,
                        created_at INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS idx_email_tokens_email ON email_tokens(email);

                    -- 用户 web 会话（设备列表 / 逐个下线）。
                    --
                    -- 与既有的无状态签名 cookie **并存，不是替换**：cookie 里带 sid，
                    -- 这里记一行；cookie 里没有 sid 的是加表之前签发的，照旧按 pw_version
                    -- 校验。两种 token 都受 pw_version 约束（见 bump_pw_version）。
                    --
                    -- 下线不删行：用户要看的是「哪台设备在什么时候被下线的」，删了就只剩
                    -- 「这台不见了」。行本身有 expires_at，过期行不再有安全含义。
                    CREATE TABLE IF NOT EXISTS user_sessions (
                        sid            TEXT PRIMARY KEY,
                        email          TEXT NOT NULL,
                        user_agent     TEXT,
                        ip             TEXT,
                        created_at     INTEGER,
                        last_seen      INTEGER,
                        expires_at     INTEGER,
                        revoked_at     INTEGER,
                        revoked_reason TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_user_sessions_email
                        ON user_sessions(email, last_seen);

                    CREATE TABLE IF NOT EXISTS meta (
                        key   TEXT PRIMARY KEY,
                        value TEXT
                    );

                    -- 逐维健康结论（凭据 / 服务路径 / 能力）。与 accounts.status 分开存：
                    -- status 回答「能不能接流量」，这张表回答「哪一维坏了」。分开还有
                    -- 一个直接好处：描述性记录可以独立于账号状态演进，加一维不需要动
                    -- accounts 的行结构，也不需要碰选号查询。
                    CREATE TABLE IF NOT EXISTS account_probe_dimensions (
                        token      TEXT PRIMARY KEY,
                        payload    TEXT NOT NULL,
                        checked_at INTEGER
                    );
                    """
                )
                _add_missing_columns(conn)
                from utils.stable_identity import initialize
                initialize(conn)
                conn.execute('''CREATE TABLE IF NOT EXISTS credential_leases (
                    account_id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    credential_version INTEGER NOT NULL, credential_fingerprint TEXT NOT NULL,
                    source_fingerprint TEXT NOT NULL, kind TEXT NOT NULL,
                    expires_at INTEGER NOT NULL, submitted INTEGER NOT NULL DEFAULT 0
                )''')
                from utils.payment_store import migrate as migrate_payments
                migrate_payments(conn)
                from utils.entitlement_store import migrate
                migrate(conn)
                from utils.communications import migrate as migrate_communications
                from utils.experience_tasks import migrate as migrate_experience
                from utils.usage_details import migrate as migrate_usage
                conn.execute('BEGIN IMMEDIATE')
                migrate_communications(conn)
                migrate_experience(conn)
                migrate_usage(conn)
                from utils.feature_quotas import migrate as migrate_feature_quotas
                migrate_feature_quotas(conn)
                from utils import trial_window
                from utils.promotions import migrate as migrate_promotions
                migrate_promotions(conn)
                from utils.referrals import migrate as migrate_referrals
                migrate_referrals(conn)
                trial_window.convert_unused(conn)
                conn.commit()
            _INITIALIZED = True
            logger.info(f"[store] db ready at {_db_path()}")
        except Exception as e:
            logger.error(f"[store] init_db failed: {e}")


# 既有库的增量列：CREATE TABLE IF NOT EXISTS 不会给已存在的表补列，
# 老库需要 ALTER 一次。只加可空列（或带常量默认值的 NOT NULL 列，SQLite 允许），
# 不改类型不删列，因此对回滚安全 —— 旧代码看不见新列，照常工作。
_ADDED_COLUMNS = (
    # Paid Chat sidebar state remains durable across processes. Hidden rows keep
    # ownership as a tombstone so a late stream cannot reassign deleted history.
    ("conversations", "is_archived", "INTEGER NOT NULL DEFAULT 0"),
    ("conversations", "is_visible", "INTEGER NOT NULL DEFAULT 1"),
    ("orders", "payment_provider", "TEXT"),
    ("orders", "payment_method", "TEXT"),
    ("orders", "currency", "TEXT"),
    ("orders", "expires_at", "INTEGER"),
    ("orders", "amount_minor", "INTEGER"),
    ("orders", "duration_seconds", "INTEGER"),
    ("orders", "snapshot_tier", "TEXT"),
    ("orders", "snapshot_density", "TEXT"),
    ("orders", "snapshot_seat_count", "INTEGER"),
    ("orders", "catalog_version", "INTEGER"),
    ("orders", "service_start_at", "INTEGER"),
    ("orders", "verified_paid_at", "INTEGER"),
    ("orders", "payment_time_source", "TEXT"),
    ("orders", "activation_status", "TEXT"),
    # 密码版本：改密 / 重置密码时 +1，旧会话 token 里的 pwv 对不上即失效。
    # 默认 1 让老行天然等于「从未改过密」，无需数据回填。
    ("user_auth", "pw_version", "INTEGER NOT NULL DEFAULT 1"),
    # 预留归属进程实例 id（格式 "<pid>:<uuid>"），用于孤儿预留回收。
    # 旧库升级时补空列；旧行 NULL 表示来源未知，回收时不触碰（保守处理）。
    ("trial_reservations", "instance_id", "TEXT"),
    # 账号注销：申请时刻与到期（保留期结束）时刻。两列一起用，不新增状态表 ——
    # 「注销中」是 user_auth.status 上的一个值，申请时间与到期时间挂在同一行上，
    # 三者的真相源只有一个。旧行 NULL = 从未申请过注销，无需回填。
    ("user_auth", "deletion_requested_at", "INTEGER"),
    ("user_auth", "deletion_due_at", "INTEGER"),
)


def _add_missing_columns(conn) -> None:
    """幂等补列：列已存在则跳过（老库升级路径）。"""
    for table, column, coltype in _ADDED_COLUMNS:
        try:
            existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
                logger.info(f"[store] migrated: {table}.{column} added")
        except Exception as e:
            logger.error(f"[store] add column {table}.{column} failed: {e}")


# --------------------------------------------------------------------------- meta

def get_meta(key: str, *, strict: bool = False) -> Optional[str]:
    try:
        with _connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row[0] if row else None
    except Exception as e:
        logger.error(f"[store] get_meta error: {e}")
        if strict:
            raise StoreError("metadata read unavailable") from e
        return None


def set_meta(key: str, value: str) -> None:
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
    except Exception as e:
        logger.error(f"[store] set_meta error: {e}")


def compare_and_set_meta(key: str, expected: Optional[str], value: str) -> bool:
    """单事务更新配置快照；过期编辑不得覆盖另一管理员的新设置。"""
    try:
        with _WRITE_LOCK, closing(_connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
                if (row[0] if row else None) != expected:
                    conn.execute('ROLLBACK')
                    return False
                conn.execute('INSERT INTO meta (key, value) VALUES (?, ?) '
                             'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))
                conn.execute('COMMIT')
                return True
            except BaseException:
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
                raise
    except Exception as exc:
        raise StoreError('metadata update unavailable') from exc


# Outcome codes for bind_payment_transaction. Callers must switch on these instead of
# collapsing them into a bool: "already bound to this order" (idempotent, let it
# through) and "bound to another order" (replay, refuse) are opposite decisions.
PAYMENT_TXN_BOUND = "bound"
PAYMENT_TXN_IDEMPOTENT = "idempotent"
PAYMENT_TXN_CONFLICT = "conflict"


def bind_payment_transaction(key: str, order_id: str) -> str:
    """Atomically claim ``key`` (a provider transaction id) for ``order_id``.

    Returns :data:`PAYMENT_TXN_BOUND` (new claim), :data:`PAYMENT_TXN_IDEMPOTENT`
    (this order already owns it) or :data:`PAYMENT_TXN_CONFLICT` (another order owns
    it). Raises :class:`StoreError` when the read, the write or the transaction fails.

    The read and the write must be one transaction. ``get_meta`` -> ``set_meta`` is two,
    so two concurrent callbacks carrying the same provider transaction id can both read
    "unbound" and both claim it, settling one payment against two orders. BEGIN IMMEDIATE
    (plus ``_WRITE_LOCK`` for in-process callers) makes the loser observe the winner's
    row instead of a stale empty one.

    Unlike ``get_meta``/``set_meta`` this never swallows a failure: "the binding store is
    unreadable" is a different fact from "no binding", and collapsing the two is what
    lets a database hiccup fail open into settlement.
    """
    if not key or not order_id:
        raise StoreError("payment transaction binding requires a key and an order id")
    try:
        with _WRITE_LOCK, closing(_connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                if row is None:
                    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (key, order_id))
                    conn.execute("COMMIT")
                    return PAYMENT_TXN_BOUND
                # A row that exists but does not hold this exact order id owns the
                # transaction — including a blank legacy value: refuse rather than guess.
                matched = row[0] == order_id
                conn.execute("ROLLBACK")
                return PAYMENT_TXN_IDEMPOTENT if matched else PAYMENT_TXN_CONFLICT
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except Exception as exc:
        logger.error("[store] payment transaction binding unavailable")
        raise StoreError("payment transaction binding unavailable") from exc


def is_migrated() -> bool:
    return get_meta("migrated") == "1"


# ----------------------------------------------------------------------- accounts

def _account_row_to_dict(row: tuple, cols: List[str]) -> Dict[str, Any]:
    return dict(zip(cols, row))


_ACCOUNT_SELECT_COLS = [
    "token", "token_type", "plan_type", "real_email", "nickname", "status",
    "proxy_name", "proxy_url", "group_name", "impersonate", "user_agent", "note",
    "refresh_info", "fingerprint", "last_health_check", "created_at", "updated_at",
    "account_id", "credential_version",
]


def get_account(token: str) -> Optional[Dict[str, Any]]:
    try:
        with _connect() as conn:
            row = conn.execute(
                f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts WHERE token=?",
                (token,),
            ).fetchone()
            return _account_row_to_dict(row, _ACCOUNT_SELECT_COLS) if row else None
    except Exception as e:
        logger.error(f"[store] get_account error: {e}")
        return None


def get_account_snapshot(*, token: Optional[str] = None,
                         account_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Read one current credential generation for policy I/O; fail closed."""
    if (token is None) == (account_id is None):
        raise ValueError("provide exactly one account locator")
    column, value = ("token", token) if token is not None else ("account_id", account_id)
    try:
        with _connect() as conn:
            row = conn.execute(
                f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts WHERE {column}=?",
                (value,),
            ).fetchone()
            return _account_row_to_dict(row, _ACCOUNT_SELECT_COLS) if row else None
    except Exception as exc:
        raise StoreError("account identity lookup unavailable") from exc


def list_accounts() -> List[Dict[str, Any]]:
    try:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts ORDER BY rowid"
            ).fetchall()
            return [_account_row_to_dict(r, _ACCOUNT_SELECT_COLS) for r in rows]
    except Exception as e:
        logger.error(f"[store] list_accounts error: {e}")
        return []


# --------------------------------------------------------------- account identity
# One ``accounts`` row is a *credential*; it is not one *account*. A ``sess-`` cookie
# that rotates leaves its old key behind, and a history import wrote a row per token
# file line -- measured on production 2026-09-14, one account had 9 duplicate pro
# session rows plus 2 ``plan_type=unknown`` leftovers. Selection used to weigh those
# rows one at a time, so that account absorbed roughly nine times its share of
# traffic. That is not merely waste: one upstream account taking far more request
# density than expected is the pattern that gets an account rate-limited or banned,
# which is exactly the hazard the antiban layer exists to avoid.
#
# The identity is ``real_email``, the profile email decoded from the account's own
# access token (``gateway.identity.decode_account_identity``). Every row describing
# one account carries the same value, and reading it needs no credential resolution
# on the selection path. A row with no decoded identity carries no evidence that it
# belongs to any other row, so it keeps its own token as its identity: merging those
# would drop a real candidate, and under-serving is not the cure for over-serving.
_UNKNOWN_PLANS = {"", "unknown"}
_IDENTITY_SNAPSHOT = ContextVar('account_identity_snapshot', default=None)


@contextmanager
def account_identity_snapshot(conn):
    """Cache immutable credential membership only inside one caller's DB snapshot."""
    groups, index = {}, {}
    for raw in conn.execute('SELECT token,real_email,refresh_info FROM accounts ORDER BY rowid'):
        key = account_identity_key(dict(zip(('token', 'real_email', 'refresh_info'), raw)))
        groups.setdefault(key, []).append(raw[0])
        index[raw[0]] = key
    marker = _IDENTITY_SNAPSHOT.set((conn, groups, index))
    try:
        yield
    finally:
        _IDENTITY_SNAPSHOT.reset(marker)


def account_identity_key(row: Dict[str, Any]) -> str:
    """Which *account* a row describes, as opposed to which credential it holds."""
    import base64
    try:
        info = json.loads(row.get('refresh_info') or '{}')
        credentials = info.get('credential_set') or {}
        at = credentials.get('access_token') or info.get('token') or row.get('token') or ''
        part = at.split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
        auth = claims.get('https://api.openai.com/auth') or {}
        workspace, member = auth.get('chatgpt_account_id'), auth.get('chatgpt_user_id')
        if isinstance(workspace, str) and workspace and isinstance(member, str) and member:
            return 'workspace:' + workspace + ':member:' + member
    except (ValueError, TypeError, AttributeError, IndexError):
        pass
    email = (row.get("real_email") or "").strip().lower()
    if email:
        return "email:" + email
    return "token:" + (row.get("token") or "")


def _representative_rank(row: Dict[str, Any]):
    """Ordering for picking the one row that stands for an account (lower is better).

    Health first: a healthy row on the same account must not be lost behind an
    error-listed duplicate, or dedupe would read as "this account is gone".
    Then a known tier, so a ``plan_type=unknown`` leftover cannot shadow the row
    that says what the account is. Then the row the pool has actually been using:
    ``refresh_info`` is only written for keys the pool refreshed, so it separates
    the live credential from the metadata-less residue. Newest wins ties.
    """
    healthy = 0 if row.get("status") == "healthy" else 1
    plan = (row.get("plan_type") or "").strip().lower()
    known_plan = 0 if plan not in _UNKNOWN_PLANS else 1
    has_cache = 0 if row.get("refresh_info") else 1
    return (healthy, known_plan, has_cache, -int(row.get("updated_at") or 0))


def dedupe_accounts(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse rows that describe the same account into one representative each.

    Input order is the output order (first appearance of an identity wins the
    position), so callers that were ordered by ``rowid`` stay deterministic.
    """
    best: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for row in rows:
        key = account_identity_key(row)
        current = best.get(key)
        if current is None:
            best[key] = row
            order.append(key)
        elif _representative_rank(row) < _representative_rank(current):
            best[key] = row
    return [best[key] for key in order]


# The ``accounts``-table form of :func:`account_identity_key`: ``strip().lower()``,
# spelled in SQL. It lives here, beside the Python form, so the two are read as one
# rule -- split across two files they would drift, and one of them would silently
# start answering a different question. ``char(9)`` through ``char(32)`` is the ASCII
# whitespace ``str.strip()`` removes; a row whose email carries whitespace outside
# that class simply fails to group here, which degrades to the old
# count-this-token-only behaviour rather than merging two accounts.
_ACCOUNT_IDENTITY_SQL = (
    "lower(trim(coalesce(real_email, ''),"
    " char(9)||char(10)||char(11)||char(12)||char(13)||char(32)))"
)


def sibling_account_tokens(conn, token: str) -> List[str]:
    """Tokens of every row that describes the same *account* as ``token``.

    Takes an open connection because the caller is inside a transaction it must not
    leave: ``seed_lifecycle._transition`` decides admission under ``BEGIN IMMEDIATE``,
    and re-reading the account table through a second connection would be reading
    outside that transaction's snapshot.

    Capacity and exclusivity are properties of the account -- a real resource --
    while a row is only a description of a credential. Counting the peers of an
    account by one token therefore under-counts: a peer bound through a sibling row
    is invisible, so a shared account with N rows admits N times its quota and a solo
    account takes a second exclusive occupant.

    A row with no decoded identity is returned alone. Nothing ties it to another row,
    and merging on a guess would deny a candidate that may well be a distinct account
    -- under-serving is not the cure for over-serving (see ``account_identity_key``).
    """
    cached = _IDENTITY_SNAPSHOT.get()
    if cached is not None and cached[0] is conn:
        return cached[1].get(cached[2].get(token), [token])
    columns = ('token', 'real_email', 'refresh_info')
    row = conn.execute('SELECT token,real_email,refresh_info FROM accounts WHERE token=?', (token,)).fetchone()
    if not row:
        return [token]
    identity = account_identity_key(dict(zip(columns, row)))
    # Keep workspace/member distinctions even when the email happens to match.
    rows = conn.execute('SELECT token,real_email,refresh_info FROM accounts ORDER BY rowid').fetchall()
    return [r[0] for r in rows if account_identity_key(dict(zip(columns, r))) == identity] or [token]


def account_accepts_new(conn, token: str) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key='pool.controls.v1'").fetchone()
    controls = json.loads(row[0]) if row else {}
    siblings = sibling_account_tokens(conn, token)
    ids = conn.execute('SELECT account_id FROM accounts WHERE token IN (' +
                       ','.join('?' for _ in siblings) + ')', siblings).fetchall()
    return all(not controls.get(aid, {}).get('paused') and not controls.get(aid, {}).get('archived')
               for (aid,) in ids)


def _rows_for_tokens(tokens: List[str]) -> List[Dict[str, Any]]:
    """Rows for the given tokens; tokens with no row are simply absent."""
    if not tokens:
        return []
    try:
        with _connect() as conn:
            out: List[Dict[str, Any]] = []
            # Chunked: SQLite caps host parameters, and a fleet can be large.
            for start in range(0, len(tokens), 400):
                chunk = tokens[start:start + 400]
                placeholders = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts "
                    f"WHERE token IN ({placeholders})",
                    list(chunk),
                ).fetchall()
                out.extend(_account_row_to_dict(r, _ACCOUNT_SELECT_COLS) for r in rows)
            return out
    except Exception as e:
        logger.error(f"[store] _rows_for_tokens error: {e}")
        return []


def dedupe_tokens(tokens: Iterable[str]) -> List[str]:
    """One credential per account identity, order-stable, for selection paths.

    ``token_list`` is an in-memory cache: an operator importing a second cookie for
    an account that is already in the pool only appends to it. A selection path that
    weighs that list by length hands one account two shares. Identity comes from the
    row, so the list here is a view of the pool, not of the credential count.

    A token with no readable row -- or every token, if the database cannot be read --
    keeps its own identity. Degrading to the input is deliberate: a failed identity
    read must not silently drop a candidate, because under-serving is not a fix for
    over-serving.
    """
    ordered = [t for t in dict.fromkeys(tokens) if t]
    if not ordered:
        return []
    rows = {r["token"]: r for r in _rows_for_tokens(ordered)}
    best: Dict[str, str] = {}
    order: List[str] = []
    for token in ordered:
        row = rows.get(token) or {"token": token}
        key = account_identity_key(row)
        current = best.get(key)
        if current is None:
            best[key] = token
            order.append(key)
        elif _representative_rank(row) < _representative_rank(rows.get(current) or {"token": current}):
            best[key] = token
    return [best[key] for key in order]


def get_account_by_plan(plan_type: str, status: Optional[str] = "healthy") -> List[Dict[str, Any]]:
    """Return one row per account in a tier, filtered by status (None = any).

    This is a selection query, not an inventory listing: an account holding several
    rows (rotated cookies, ``plan_type=unknown`` leftovers) is one candidate here.
    Use :func:`list_accounts` to see every row.
    """
    try:
        with _connect() as conn:
            if status:
                rows = conn.execute(
                    f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts "
                    "WHERE plan_type=? AND status=? ORDER BY rowid",
                    (plan_type, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts "
                    "WHERE plan_type=? ORDER BY rowid",
                    (plan_type,),
                ).fetchall()
            return dedupe_accounts([_account_row_to_dict(r, _ACCOUNT_SELECT_COLS) for r in rows])
    except Exception as e:
        logger.error(f"[store] get_account_by_plan error: {e}")
        return []


def get_healthy_accounts() -> List[Dict[str, Any]]:
    """One row per healthy account (any tier), for fallback when a tier pool is empty.

    Deduped for the same reason as :func:`get_account_by_plan`: duplicate rows must
    not multiply an account's share of the fallback pool.
    """
    try:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts WHERE status='healthy' ORDER BY rowid"
            ).fetchall()
            return dedupe_accounts([_account_row_to_dict(r, _ACCOUNT_SELECT_COLS) for r in rows])
    except Exception as e:
        logger.error(f"[store] get_healthy_accounts error: {e}")
        return []


def upsert_account(token: str, **fields: Any) -> None:
    """Partial upsert. Only non-None whitelisted fields are written; updated_at bumped."""
    if not token:
        return
    cols = [c for c in fields if c in ACCOUNT_COLUMNS and c != "token" and fields[c] is not None]
    if not cols:
        return
    now = int(time.time())
    if "updated_at" not in cols:
        cols.append("updated_at")
    values = [fields[c] if c != "updated_at" else now for c in cols]
    col_sql = ", ".join(cols)
    val_sql = ", ".join("?" for _ in cols)
    upd_sql = ", ".join(f"{c}=excluded.{c}" for c in cols)
    sql = (
        f"INSERT INTO accounts (token, {col_sql}) VALUES (?, {val_sql}) "
        f"ON CONFLICT(token) DO UPDATE SET {upd_sql}"
    )
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(sql, [token] + values)
    except Exception as e:
        logger.error(f"[store] upsert_account error: {e}")


def sync_account_presence(token: str, *, errored: bool) -> None:
    """Import credentials without treating inventory presence as health evidence.

    Error signals can restrict a healthy row; clearing an error list requires a
    separate successful health probe before an unhealthy row becomes routable.
    """
    status = "unhealthy" if errored else "healthy"
    now = int(time.time())
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(
                "INSERT INTO accounts (token, status, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(token) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at "
                "WHERE accounts.status='healthy' AND excluded.status='unhealthy'",
                (token, status, now),
            )
    except Exception as exc:
        raise StoreError("account inventory persistence unavailable") from exc


def apply_health_probe(token: str, expected_status: str, status: str, checked_at: int,
                       *, expected_version: Optional[int] = None) -> bool:
    """Apply probe evidence only to an unchanged, probe-managed account.

    A probe never inserts accounts or clears manual/circuit restrictions. False
    means its snapshot is stale; persistence failures remain explicit.
    """
    if expected_status not in {"healthy", "degraded", "unhealthy", "dead"} \
            or status not in {"healthy", "unhealthy", "degraded"}:
        return False
    try:
        with _WRITE_LOCK, _connect() as conn:
            result = conn.execute(
                "UPDATE accounts SET status=?, last_health_check=?, updated_at=? "
                "WHERE token=? AND status=? AND COALESCE(last_health_check, 0)<=? "
                "AND (? IS NULL OR credential_version=?)",
                (status, checked_at, int(time.time()), token, expected_status, checked_at,
                 expected_version, expected_version),
            )
            return result.rowcount == 1
    except Exception as exc:
        raise StoreError("health state persistence unavailable") from exc


def set_account_status(token: str, status: str) -> bool:
    """Set an existing account's canonical routing status.

    This never creates an account: circuit signals must not turn arbitrary
    caller input into durable pool inventory.
    """
    if status not in {"healthy", "degraded", "unhealthy", "dead", "disabled"}:
        raise ValueError("invalid account status")
    try:
        with _WRITE_LOCK, _connect() as conn:
            result = conn.execute(
                "UPDATE accounts SET status=?, updated_at=? WHERE token=?",
                (status, int(time.time()), token),
            )
            return result.rowcount == 1
    except Exception as exc:
        raise StoreError("account status persistence unavailable") from exc


def delete_account(token: str) -> None:
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("DELETE FROM accounts WHERE token=?", (token,))
            conn.execute("DELETE FROM account_probe_dimensions WHERE token=?", (token,))
    except Exception as e:
        logger.error(f"[store] delete_account error: {e}")


def set_probe_dimensions(token: str, payload: str, checked_at: int) -> bool:
    """写入该账号最近一次逐维健康结论。**只更新既有的账号行**，不插入。

    与 ``apply_health_probe`` 同一个理由：一次探测不得创造号池库存。一个内存里还在、
    但账号行已被删掉的 token（轮换后的旧 key）如果在这里插出一行，号池里就会多一条
    没有任何归属的孤儿维度记录。

    Returns True when a row was written.
    """
    if not token or not payload:
        return False
    try:
        with _WRITE_LOCK, _connect() as conn:
            account = conn.execute("SELECT account_id,credential_version,status FROM accounts WHERE token=?", (token,)).fetchone()
            if account is None:
                return False
            # Bind descriptive evidence to its credential generation. This does
            # not change health or admission; old generations stay historical.
            observed = json.loads(payload)
            conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         ('pool.health.generation:' + account[0], str(account[1])))
            if account[2] in ('unhealthy', 'dead', 'degraded') and observed.get('credential_version', account[1]) == account[1]:
                from utils.pool_health_evidence import reason, remember
                remember(conn, account[0], [reason(source, entry.get('reason'), checked_at, account[1])
                    for source, entry in observed.get('dimensions', {}).items()
                    if source in ('credential', 'service', 'memory_policy', 'subscription')
                    and isinstance(entry, dict) and entry.get('status') == 'failed'])
            conn.execute(
                "INSERT INTO account_probe_dimensions (token, payload, checked_at) VALUES (?, ?, ?) "
                "ON CONFLICT(token) DO UPDATE SET payload=excluded.payload, checked_at=excluded.checked_at",
                (token, payload, int(checked_at)),
            )
            return True
    except Exception as exc:
        raise StoreError("probe dimensions persistence unavailable") from exc


def get_probe_dimensions(token: str) -> Optional[Dict[str, Any]]:
    """最近一次逐维结论；没有记录或记录不可解析时返回 None。

    解析失败与「没有记录」都返回 None 而不是抛：这是一份描述性记录，读不到它不该
    让面板报错，更不该让任何判定路径失败。
    """
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT payload FROM account_probe_dimensions WHERE token=?", (token,)
            ).fetchone()
    except Exception as e:
        logger.error(f"[store] get_probe_dimensions error: {e}")
        return None
    if not row or not row[0]:
        return None
    try:
        payload = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


# A failed write must not leave an older ok verdict usable in this process.
# Scope by database too: tests and operator tools can use independent stores.
_MEMORY_WRITE_BLOCKED = set()


def _memory_proof_matches(policy, account) -> bool:
    """Committed settings evidence belongs to the stable account, not its AT.

    Legacy rows are associated by the existing token-keyed inventory relation;
    account deletion removes those rows. Newly written proof records identity.
    Credential generation protects in-flight writes through set_memory_policy's
    CAS, without expiring account-level facts on every normal ST renewal.
    """
    return (isinstance(policy, dict)
            and policy.get('account_id', account[0]) == account[0])


def set_memory_policy(token: str, policy: dict, checked_at: int, *,
                      expected_account_id: Optional[str] = None,
                      expected_credential_version: Optional[int] = None) -> bool:
    """Merge policy evidence, optionally only for the probed identity/version.

    BEGIN IMMEDIATE makes checking the credential generation and writing proof
    atomic even when another process rotates or deletes the account. A rejected
    stale write must not invalidate a newer generation's successful evidence.
    """
    key = (_db_path(), token)
    already_blocked = key in _MEMORY_WRITE_BLOCKED
    _MEMORY_WRITE_BLOCKED.add(key)
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            account = conn.execute(
                "SELECT account_id,credential_version FROM accounts WHERE token=?", (token,),
            ).fetchone()
            if (account is None
                    or (expected_account_id is not None and account[0] != expected_account_id)
                    or (expected_credential_version is not None and account[1] != expected_credential_version)):
                if not already_blocked:
                    _MEMORY_WRITE_BLOCKED.discard(key)
                return False
            row = conn.execute("SELECT payload FROM account_probe_dimensions WHERE token=?", (token,)).fetchone()
            try:
                payload = json.loads(row[0]) if row else {}
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            if not isinstance(payload.get("dimensions"), dict):
                payload["dimensions"] = {}
            previous = payload["dimensions"].get("memory_policy", {})
            incoming = {**policy, "checked_at": int(checked_at),
                        "account_id": account[0], "credential_version": account[1]}
            incoming.pop("last_verified_off", None)
            # A periodic check first records that verification is in flight. Keep
            # the previous, account-bound off proof in a separate field so an
            # already-delivered seat can continue during that bounded interval.
            # Terminal unknown/failed results remain fail-closed because the
            # reader below only accepts the explicit pending state.
            if (incoming.get("status") == "refresh_pending" and not already_blocked
                    and _memory_proof_matches(previous, account)):
                proof = (previous if previous.get("status") == "ok"
                         else previous.get("last_verified_off", {}) if previous.get("status") == "refresh_pending"
                         else {})
                if isinstance(proof, dict) and proof.get("status") == "ok" and _memory_proof_matches(proof, account):
                    incoming["last_verified_off"] = {
                        **proof, "checked_at": proof.get("checked_at", payload.get("checked_at")),
                        "account_id": account[0]}
            payload["dimensions"]["memory_policy"] = incoming
            payload["checked_at"] = int(checked_at)
            conn.execute(
                "INSERT INTO account_probe_dimensions(token,payload,checked_at) VALUES (?,?,?) "
                "ON CONFLICT(token) DO UPDATE SET payload=excluded.payload,checked_at=excluded.checked_at",
                (token, json.dumps(payload, sort_keys=True), int(checked_at)))
        _MEMORY_WRITE_BLOCKED.discard(key)
        return True
    except Exception as exc:
        raise StoreError("memory policy persistence unavailable") from exc


def account_memory_ready(token: str, *, conn=None, now=None, existing=False) -> bool:
    """Require durable recent off proof; ``existing`` permits only pending recheck.

    New supply always uses the current successful verdict. An existing binding may
    use the previous successful proof only while the maintenance worker has
    explicitly marked verification as pending and the proof is still within the
    normal TTL and belongs to the same stable account. Health and
    entitlement retention remain separate checks owned by the caller.
    """
    from gateway.memory_policy import MEMORY_PROOF_SECONDS
    if (_db_path(), token) in _MEMORY_WRITE_BLOCKED:
        return False
    try:
        if conn is None:
            with _connect() as connection:
                return account_memory_ready(token, conn=connection, now=now, existing=existing)
        row = conn.execute("SELECT p.payload,a.account_id,a.credential_version FROM account_probe_dimensions p "
                           "JOIN accounts a ON a.token=p.token WHERE p.token=?", (token,)).fetchone()
        payload = json.loads(row[0]) if row else {}
        policy = payload.get("dimensions", {}).get("memory_policy", {})
        ts = int(time.time()) if now is None else now
        if row is None or not _memory_proof_matches(policy, row[1:]):
            return False
        if policy.get("status") == "ok":
            evidence = policy
        elif (existing and policy.get("status") == "refresh_pending"
              and isinstance(policy.get("last_verified_off"), dict)):
            evidence = policy["last_verified_off"]
            if evidence.get("status") != "ok" or not _memory_proof_matches(evidence, row[1:]):
                return False
        else:
            return False
        stamp = evidence.get("checked_at", payload.get("checked_at"))
        if type(stamp) is not int or not 0 <= ts - stamp <= MEMORY_PROOF_SECONDS:
            return False
        settings = evidence.get("settings", {})
        required = ("m3m",) if "m3m" in settings else ("sunshine", "moonshine")
        return (all(settings.get(feature) is False for feature in required)
                and settings.get("hive_referenced_in_internal_knowledge", False) is False)
    except (TypeError, ValueError, AttributeError, sqlite3.Error):
        return False


def annotate_account(token: str, **fields: Any) -> bool:
    """Update whitelisted fields on an existing account row; never insert.

    ``refresh_info`` and ``fingerprint`` describe an account that was imported;
    they are not themselves evidence that one exists. Writing them with an
    upsert invented rows for tokens the caller merely had in memory -- a rotated
    key whose original row was gone, for instance -- and those rows carried no
    plan_type, so they were permanent dead weight in the pool inventory.

    Returns True when a row was updated.
    """
    if not token:
        return False
    cols = [c for c in fields if c in ACCOUNT_COLUMNS and c != "token" and fields[c] is not None]
    if not cols:
        return False
    values = [fields[c] for c in cols]
    now = int(time.time())
    sets = ", ".join(f"{c}=?" for c in cols)
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                f"UPDATE accounts SET {sets}, updated_at=? WHERE token=?",
                values + [now, token],
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[store] annotate_account error: {e}")
        return False


def _rotation_placeholder(conn, target: dict, source: dict) -> bool:
    """Only a bare refresh-cache residue may be absorbed by a rotation."""
    ignored = {"token", "token_type", "refresh_info", "updated_at", "account_id",
               "credential_version", "status"}
    if (target.get("status") != "healthy" or target.get("credential_version") != 1
            or any(value is not None and value != "" for key, value in target.items() if key not in ignored)):
        return False
    for table, column in (("users", "current_account"), ("conversations", "account"),
                          ("usage_events", "account"), ("account_probe_dimensions", "token")):
        if conn.execute(f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (target["token"],)).fetchone():
            return False
    # A bare cached row can still explicitly describe a different workspace.
    try:
        source_info = json.loads(source.get("refresh_info") or "{}")
        target_info = json.loads(target.get("refresh_info") or "{}")
        if not isinstance(source_info, dict) or not isinstance(target_info, dict):
            return False
        a, b = source_info.get("account_id"), target_info.get("account_id")
        if a and b and a != b:
            return False
    except (TypeError, ValueError):
        return False
    return True


def rename_account(old_token: str, new_token: str, *, connection=None,
                   refresh_info: Optional[str] = None) -> bool:
    """Move an account row onto a rotated token, carrying its metadata.

    A rotated ``sess-`` cookie invalidates the previous one, so the row keyed by
    the old value must not stay routable. Renaming keeps one row per account:
    deleting and re-inserting would drop plan_type, and the tier is what pool
    selection queries on.

    Older refresh-map writers could leave a bare target row with only cached
    refresh metadata. Such an unreferenced placeholder may be absorbed; current
    refresh-map writers annotate existing accounts only. Repeated rotations do
    not increment the version again.

    Live bindings and conversation account references move with the row. Usage
    events retain their original credential annotation. A target that already
    represents an imported or referenced account is rejected without mutations.
    """
    if not old_token or not new_token or old_token == new_token:
        return False
    from utils import seed_lifecycle
    # Cold antiban import loads globals, whose legacy migration takes this same
    # non-reentrant write lock. Resolve the dependency before the transaction.
    from utils.antiban.concurrency import anon_id
    now = int(time.time())
    try:
        with (nullcontext() if connection is not None else _WRITE_LOCK):
            with (nullcontext(connection) if connection is not None else closing(_connect())) as conn:
                if connection is None:
                    conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts WHERE token=?",
                    (old_token,),
                ).fetchone()
                if row is None:
                    return False
                source = _account_row_to_dict(row, _ACCOUNT_SELECT_COLS)
                target_row = conn.execute(
                    f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts WHERE token=?",
                    (new_token,),
                ).fetchone()
                target = _account_row_to_dict(target_row, _ACCOUNT_SELECT_COLS) if target_row else None
                if target is not None and not _rotation_placeholder(conn, target, source):
                    # A second imported account is a conflict, even with equal email.
                    return False
                seed_lifecycle.move_order_reservations(conn, old_token, new_token)
                # Both tags and imported identity use credential digests. Move
                # them with the stable account or a later import can duplicate it.
                for metadata_key in ("pool.account_tags.v1", "pool.identities.v1"):
                    metadata_row = conn.execute(
                        "SELECT value FROM meta WHERE key=?", (metadata_key,)
                    ).fetchone()
                    if metadata_row:
                        metadata = json.loads(metadata_row[0])
                        if not isinstance(metadata, dict):
                            raise ValueError("Invalid account metadata")
                        if anon_id(old_token) in metadata:
                            metadata[anon_id(new_token)] = metadata.pop(anon_id(old_token))
                            conn.execute(
                                "UPDATE meta SET value=? WHERE key=?",
                                (json.dumps(metadata, ensure_ascii=False), metadata_key),
                            )
                if target is not None:
                    # Preserve the source row/ID. Only its placeholder's newer cached
                    # credential annotation may override source metadata.
                    conn.execute("DELETE FROM accounts WHERE token=?", (new_token,))
                    if target.get("refresh_info") is not None:
                        conn.execute("UPDATE accounts SET refresh_info=? WHERE token=?",
                                     (target["refresh_info"], old_token))
                conn.execute(
                    "UPDATE accounts SET token=?, refresh_info=COALESCE(?,refresh_info), updated_at=? WHERE token=?",
                    (new_token, refresh_info, now, old_token),
                )
                conn.execute(
                    "UPDATE users SET current_account=? WHERE current_account=?",
                    (new_token, old_token),
                )
                # 逐维结论跟着账号行走。它按 token 主键存，不搬就留成一条按旧 key 索引的
                # 孤儿记录：账号轮换后面板读不到任何维度，直到下一轮扫描才重新观测到。
                conn.execute(
                    "UPDATE OR REPLACE account_probe_dimensions SET token=? WHERE token=?",
                    (new_token, old_token),
                )
                # 会话行记的是**创建它时那一行的 token**，而列表按「跟号走」用当前 token
                # 过滤。不搬这一处，号池续期（NextAuth 换 token）之后用户自己的历史会从
                # 列表里整段消失 —— 实测：两个 seed 的列表同时变成 items: []，把这一列改
                # 回当前 token 后两条又都回来了。
                #
                # 轮换不是切号：账号没变，历史不该跟着变。上面两处已经搬了，这里原本是漏的。
                conn.execute(
                    "UPDATE conversations SET account=? WHERE account=?",
                    (new_token, old_token),
                )
                if connection is None:
                    conn.commit()
        return True
    except Exception as e:
        if connection is not None:
            raise StoreError("account rotation unavailable") from None
        logger.error(f"[store] rename_account error: {type(e).__name__}")
        return False


# -------------------------------------------------------------------------- users

def get_user(seed: str) -> Optional[Dict[str, Any]]:
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT seed, plan_type, current_account, status, created_at, updated_at "
                "FROM users WHERE seed=?",
                (seed,),
            ).fetchone()
            if not row:
                return None
            return {
                "seed": row[0], "plan_type": row[1], "current_account": row[2],
                "status": row[3], "created_at": row[4], "updated_at": row[5],
            }
    except Exception as e:
        logger.error(f"[store] get_user error: {e}")
        return None


def upsert_user(seed: str, **fields: Any) -> None:
    if not seed:
        return
    now = int(time.time())
    allowed = {"plan_type", "current_account", "status"}
    cols = [c for c in fields if c in allowed and fields[c] is not None]
    cols.append("updated_at")
    values = [fields[c] if c != "updated_at" else now for c in cols]
    col_sql = ", ".join(cols)
    val_sql = ", ".join("?" for _ in cols)
    upd_sql = ", ".join(f"{c}=excluded.{c}" for c in cols)
    sql = (
        f"INSERT INTO users (seed, {col_sql}) VALUES (?, {val_sql}) "
        f"ON CONFLICT(seed) DO UPDATE SET {upd_sql}"
    )
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(sql, [seed] + values)
    except Exception as e:
        logger.error(f"[store] upsert_user error: {e}")


def delete_user(seed: str) -> None:
    """Delete a user row and cascade-delete its conversations."""
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("DELETE FROM conversations WHERE seed=?", (seed,))
            conn.execute("DELETE FROM users WHERE seed=?", (seed,))
    except Exception as e:
        logger.error(f"[store] delete_user error: {e}")


def list_users() -> List[Dict[str, Any]]:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT seed, plan_type, current_account, status, created_at, updated_at "
                "FROM users ORDER BY rowid"
            ).fetchall()
            return [{
                "seed": r[0], "plan_type": r[1], "current_account": r[2],
                "status": r[3], "created_at": r[4], "updated_at": r[5],
            } for r in rows]
    except Exception as e:
        logger.error(f"[store] list_users error: {e}")
        return []


def _revoke_grants(conn, status: str, seed: Optional[str] = None) -> int:
    """Delete grant rows (and their conversations) inside one open transaction."""
    if seed is None:
        rows = conn.execute(
            "SELECT seed FROM users WHERE status=?", (status,)
        ).fetchall()
        seeds = [r[0] for r in rows]
    else:
        # The status guard stays: this revokes a *grant*, it does not delete an
        # arbitrary identity row that happens to share the name.
        seeds = [r[0] for r in conn.execute(
            "SELECT seed FROM users WHERE seed=? AND status=?", (seed, status)
        ).fetchall()]
    if seeds:
        marks = ",".join("?" for _ in seeds)
        conn.execute(f"DELETE FROM conversations WHERE seed IN ({marks})", seeds)
        conn.execute(f"DELETE FROM users WHERE seed IN ({marks})", seeds)
    return len(seeds)


def _revoke_grants_transactionally(status: str, seed: Optional[str]) -> int:
    """Run :func:`_revoke_grants` under one transaction; fail closed on any error."""
    try:
        with _WRITE_LOCK, closing(_connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                removed = _revoke_grants(conn, status, seed)
                conn.execute("COMMIT")
                return removed
            except Exception:
                conn.execute("ROLLBACK")
                raise
    except sqlite3.Error as e:
        logger.error(f"[store] revoke grants error: {e}")
        raise StoreError("operator grant revocation failed") from None


def delete_operator_grants(status: str) -> int:
    """Revoke **every** grant carrying ``status``; returns the number removed.

    This is the revoke-all primitive behind ``DELETE /seedtoken`` with
    ``seed="clear"``. It is deliberately self-contained: it selects the rows and
    deletes them in one ``BEGIN IMMEDIATE`` transaction instead of delegating to a
    ``list_users`` sweep. That sweep could not tell "no grant left" from "the read
    failed" (``list_users`` folds a storage error into an empty list), so a single
    failed read silently turned "revoke everything" into "revoke nothing" while the
    caller answered success — and the grants, not the bindings, are what authorize
    the paid pool.

    Failures raise :class:`StoreError` instead: the caller must be able to report a
    failed revocation rather than a completed one.

    ``status`` is passed in by the caller (``chatgpt.authorization`` owns the
    constant) because this module must not import the authorization layer.
    """
    return _revoke_grants_transactionally(status, None)


def delete_operator_grant(seed: str, status: str) -> bool:
    """Revoke one named grant; ``True`` when a grant row was actually removed.

    A durable grant can outlive its in-memory ``seed_map`` binding (a failed
    persist, a restart, a direct DB edit), so revocation is keyed by name against
    SQLite and does not require the binding to still exist. Returns ``False`` when
    there was no such grant — that is the caller's "not found".

    Raises :class:`StoreError` on a storage failure, like
    :func:`delete_operator_grants`.
    """
    if not seed:
        return False
    return _revoke_grants_transactionally(status, seed) > 0


# ---------------------------------------------------------------------- user_auth

_USER_AUTH_COLUMNS = {
    "password_hash", "seed", "tier_id", "status",
}

# 会话失效用的密码版本。不放进 _USER_AUTH_COLUMNS：它只能经 bump_pw_version
# 原子自增，不接受调用方传值 —— 允许直接赋值就迟早会有人写回一个旧版本号，
# 把刚吊销的会话又放回来。
_PW_VERSION_DEFAULT = 1


def _row_pw_version(value: Any) -> int:
    """老库补列前的行读出来可能是 None，统一按初始版本 1 处理。"""
    try:
        return int(value) if value is not None else _PW_VERSION_DEFAULT
    except (TypeError, ValueError):
        return _PW_VERSION_DEFAULT


def get_user_auth(email: str, strict: bool = False) -> Optional[Dict[str, Any]]:
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT email, password_hash, seed, tier_id, status, pw_version, created_at, updated_at, "
                "deletion_requested_at, deletion_due_at, user_id "
                "FROM user_auth WHERE email=?",
                (email,),
            ).fetchone()
            if not row:
                return None
            return {
                "email": row[0], "password_hash": row[1], "seed": row[2],
                "tier_id": row[3], "status": row[4], "pw_version": _row_pw_version(row[5]),
                "created_at": row[6], "updated_at": row[7],
                "deletion_requested_at": row[8], "deletion_due_at": row[9], "user_id": row[10],
            }
    except Exception:
        logger.error('[store] user_auth_lookup_unavailable')
        if strict:
            raise StoreError('User auth lookup unavailable') from None
        return None


def get_user_auth_by_seed(seed: str, strict: bool = False) -> Optional[Dict[str, Any]]:
    """Look up the SaaS account owning ``seed``.

    ``strict=True`` raises :class:`StoreError` instead of returning None when the
    query itself fails, so the entitlement layer can tell "operator seed, no row"
    (fail-open) apart from "database unreachable" (must not fail open).
    """
    if not seed:
        return None
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT email, password_hash, seed, tier_id, status, pw_version, created_at, updated_at, "
                "deletion_requested_at, deletion_due_at, user_id "
                "FROM user_auth WHERE seed=?",
                (seed,),
            ).fetchone()
            if not row:
                return None
            return {
                "email": row[0], "password_hash": row[1], "seed": row[2],
                "tier_id": row[3], "status": row[4], "pw_version": _row_pw_version(row[5]),
                "created_at": row[6], "updated_at": row[7],
                "deletion_requested_at": row[8], "deletion_due_at": row[9], "user_id": row[10],
            }
    except Exception as e:
        logger.error(f"[store] get_user_auth_by_seed error: {e}")
        if strict:
            raise StoreError(str(e)) from e
        return None


def bump_pw_version(email: str) -> int:
    """密码版本 +1（吊销该账号已签发的全部会话），返回新版本号；失败抛 StoreError。

    自增在 SQL 里做而不是「读出来 +1 再写回」：两台设备同时改密时，读-改-写会让
    后写的那次覆盖前一次，结果版本只涨了 1，其中一条旧会话就活了下来。

    吊销失败必须让调用方知道 —— 静默吞掉异常等于「提示密码已更新，但旧会话还在」，
    这正是用户改密码想要解决的那个问题。

    **同时把会话行标成已下线**（见 :func:`revoke_all_user_sessions` 的注释）：token 失效
    与会话列表是同一件事的两面。这一步是 best-effort —— 会话表缺失或写失败时不影响
    版本号自增，因为「能不能进来」由版本号决定，列表只是它的显示面。
    """
    if not email:
        raise StoreError("bump_pw_version: empty email")
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "UPDATE user_auth SET pw_version = COALESCE(pw_version, ?) + 1, updated_at = ? "
                "WHERE email = ?",
                (_PW_VERSION_DEFAULT, int(time.time()), email),
            )
            if cur.rowcount == 0:
                raise StoreError(f"bump_pw_version: no such user {email}")
            _revoke_all_sessions(conn, email, "pw_changed", int(time.time()))
            row = conn.execute(
                "SELECT pw_version FROM user_auth WHERE email=?", (email,)
            ).fetchone()
            return _row_pw_version(row[0] if row else None)
    except StoreError:
        raise
    except Exception as e:
        logger.error(f"[store] bump_pw_version error: {e}")
        raise StoreError(str(e)) from e


def upsert_user_auth(email: str, **fields: Any) -> None:
    """Partial upsert of a user_auth row. Whitelisted columns; updated_at bumped.

    Pass ``strict=True`` when the caller cannot proceed if the write did not land --
    registration is the case that matters: swallowing the error there hands the user
    a session cookie for a row that does not exist, so every page afterwards 401s
    with no explanation.
    """
    strict = bool(fields.pop("strict", False))
    if not email:
        if strict:
            raise StoreError("upsert_user_auth: empty email")
        return
    cols = [c for c in fields if c in _USER_AUTH_COLUMNS and fields[c] is not None]
    if not cols:
        if strict:
            raise StoreError("upsert_user_auth: no writable columns")
        return
    now = int(time.time())
    cols.append("updated_at")
    values = [fields[c] if c != "updated_at" else now for c in cols]
    col_sql = ", ".join(cols)
    val_sql = ", ".join("?" for _ in cols)
    upd_sql = ", ".join(f"{c}=excluded.{c}" for c in cols)
    sql = (
        f"INSERT INTO user_auth (email, {col_sql}) VALUES (?, {val_sql}) "
        f"ON CONFLICT(email) DO UPDATE SET {upd_sql}"
    )
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(sql, [email] + values)
    except Exception as e:
        logger.error(f"[store] upsert_user_auth error: {e}")
        if strict:
            raise StoreError(f"upsert_user_auth failed for {email}: {e}") from e


def list_user_auth() -> List[Dict[str, Any]]:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT email, seed, tier_id, status, created_at, updated_at, user_id "
                "FROM user_auth ORDER BY rowid"
            ).fetchall()
            return [{
                "email": r[0], "seed": r[1], "tier_id": r[2], "status": r[3],
                "created_at": r[4], "updated_at": r[5], "user_id": r[6],
            } for r in rows]
    except Exception as e:
        logger.error(f"[store] list_user_auth error: {e}")
        return []


# ----------------------------------------------------------------- user_sessions

# UA 是客户端可控输入、且可以任意长。截断只为了不让一行日志/一行库记录被撑爆，
# 不改变它的用途（设备列表只读前几十个字符就够识别）。
_UA_MAX_LEN = 300

_SESSION_COLUMNS = (
    "sid, email, user_agent, ip, created_at, last_seen, expires_at, revoked_at, revoked_reason"
)


def _session_row_to_dict(row: tuple) -> Dict[str, Any]:
    return {
        "sid": row[0], "email": row[1], "user_agent": row[2], "ip": row[3],
        "created_at": row[4], "last_seen": row[5], "expires_at": row[6],
        "revoked_at": row[7], "revoked_reason": row[8],
    }


def create_user_session(sid: str, email: str, *, user_agent: str = "", ip: str = "",
                        now: Optional[int] = None, expires_at: Optional[int] = None) -> bool:
    """登记一张会话。返回是否写成功 —— 调用方据此决定 token 里带不带 ``sid``。

    写失败不抛：签发会话是登录路径上的一步，为了一条**列表记录**让用户登不进来是本末
    倒置。调用方拿到 False 时按「加表之前的老样子」签发（不带 sid 的 token），
    这条会话进不了列表，但仍然受 ``pw_version`` 约束。
    """
    now = int(time.time()) if now is None else int(now)
    expires = int(expires_at) if expires_at is not None else now + int(configs.user_session_max_age)
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(
                "INSERT INTO user_sessions "
                "(sid, email, user_agent, ip, created_at, last_seen, expires_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (sid, email, (user_agent or "")[:_UA_MAX_LEN], ip or "", now, now, expires),
            )
        return True
    except Exception as e:
        logger.error(f"[store] create_user_session error: {e}")
        return False


def get_user_session(sid: str, strict: bool = False) -> Optional[Dict[str, Any]]:
    """Missing sessions return None; strict callers distinguish storage failure."""
    if not sid:
        return None
    try:
        with _connect() as conn:
            row = conn.execute(
                f"SELECT {_SESSION_COLUMNS} FROM user_sessions WHERE sid=?", (sid,)
            ).fetchone()
            return _session_row_to_dict(row) if row else None
    except Exception as e:
        logger.error(f"[store] get_user_session error: {e}")
        if strict:
            raise StoreError('User session storage unavailable') from e
        return None


def touch_user_session(sid: str, *, now: Optional[int] = None, interval: int = 300) -> bool:
    """更新「最后活跃」。带节流：一个页面请求一次写事务是不必要的代价。

    已下线的行不更新 —— 否则一次重放会让「已下线」的设备在列表里显得刚被人用过。
    ``interval`` 秒内已经写过就跳过（``rowcount == 0``）。
    """
    if not sid:
        return False
    now = int(time.time()) if now is None else int(now)
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "UPDATE user_sessions SET last_seen=? "
                "WHERE sid=? AND revoked_at IS NULL AND (last_seen IS NULL OR last_seen <= ?)",
                (now, sid, now - max(0, int(interval))),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[store] touch_user_session error: {e}")
        return False


def list_user_sessions(email: str, limit: int = 20) -> List[Dict[str, Any]]:
    """该账号的会话，最近活跃在前。按 email 取是**授权边界的一部分**：调用方不需要
    自己过滤别人的行。"""
    if not email:
        return []
    try:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT {_SESSION_COLUMNS} FROM user_sessions WHERE email=? "
                "ORDER BY COALESCE(last_seen, created_at) DESC LIMIT ?",
                (email, max(1, int(limit))),
            ).fetchall()
            return [_session_row_to_dict(r) for r in rows]
    except Exception as e:
        logger.error(f"[store] list_user_sessions error: {e}")
        return []


def _revoke_all_sessions(conn, email: str, reason: str, now: int) -> int:
    """吊销该账号所有**仍未吊销**的会话行（不提交，由调用方所在事务决定）。

    幂等：已经吊销过的行保持它原来的 ``revoked_at`` 与原因 —— 一台在改密时被下线的
    设备，不该因为后来又被封禁而改写成另一个时间。

    走 :func:`bump_pw_version` 的那条路一律记 ``pw_changed``：改密、重置密码、封禁
    共用同一个版本号，版本号本身不记「为什么涨的」。这个字段只用于事后排查
    （界面上统一显示「已下线」，不区分原因），所以不做归因加工。
    """
    cur = conn.execute(
        "UPDATE user_sessions SET revoked_at=?, revoked_reason=? "
        "WHERE email=? AND revoked_at IS NULL",
        (now, reason, email),
    )
    return cur.rowcount


def revoke_user_session(sid: str, *, email: str, reason: str = "revoked",
                        now: Optional[int] = None) -> bool:
    """下线一张会话。``email`` 是必需参数而不是可选的过滤条件：跨账号下线必须在数据层
    就不可能发生，不能只靠路由层记得比对。返回是否真的改动了一行（重复下线返回 False）。
    """
    if not sid or not email:
        return False
    now = int(time.time()) if now is None else int(now)
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "UPDATE user_sessions SET revoked_at=?, revoked_reason=? "
                "WHERE sid=? AND email=? AND revoked_at IS NULL",
                (now, reason, sid, email),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[store] revoke_user_session error: {e}")
        return False


def revoke_other_sessions(email: str, keep_sid: str, *, reason: str = "revoked",
                          now: Optional[int] = None) -> int:
    """下线除 ``keep_sid`` 之外的全部会话，返回条数。

    保留本机是有意的：一次「全部下线」把操作者自己也踢出去，用户会以为站点坏了，
    而下一次他可能就不敢再点了 —— 止损动作的可用性比它的彻底性更重要。
    """
    if not email:
        return 0
    now = int(time.time()) if now is None else int(now)
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "UPDATE user_sessions SET revoked_at=?, revoked_reason=? "
                "WHERE email=? AND revoked_at IS NULL AND sid<>?",
                (now, reason, email, keep_sid or ""),
            )
            return cur.rowcount
    except Exception as e:
        logger.error(f"[store] revoke_other_sessions error: {e}")
        raise StoreError("session revocation unavailable") from e


# ----------------------------------------------------------------- 账号注销状态

def request_account_deletion(email: str, *, due_at: int, now: Optional[int] = None,
                             cancel_token: str = "", token_expires_at: Optional[int] = None) -> None:
    """把账号置为「注销中」，记下申请时刻与保留期结束时刻；失败抛 StoreError。

    只改账号状态，不碰会话与订单：会话由调用方按既有的 ``bump_pw_version`` 吊销
    （登录也已由状态挡住），订单是财务凭证，不在注销范围内。

    查无此人抛错而不是静默 —— 静默返回等于告诉用户「注销已受理」，而库里什么都没变。
    """
    if not email:
        raise StoreError("request_account_deletion: empty email")
    now = int(time.time()) if now is None else int(now)
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE user_auth SET status='pending_deletion', deletion_requested_at=?, "
                "deletion_due_at=?, updated_at=? WHERE email=?",
                (now, int(due_at), now, email),
            )
            if cur.rowcount == 0:
                raise StoreError(f"request_account_deletion: no such user {email}")
            if cancel_token:
                conn.execute(
                    "INSERT INTO email_tokens (token,email,kind,expires_at,used,created_at) "
                    "VALUES (?,?,'cancel_deletion',?,0,?)",
                    (cancel_token, email, int(token_expires_at or due_at), now),
                )
    except StoreError:
        raise
    except Exception as e:
        logger.error(f"[store] request_account_deletion error: {e}")
        raise StoreError(str(e)) from e


def cancel_account_deletion(email: str, *, token: str = "") -> bool:
    """撤销注销申请：状态回到 active 并清掉两个时间戳。返回是否真的改动了一行。

    带上 ``status='pending_deletion'`` 这个条件是有意的：撤销只能撤销一个**正在进行**
    的注销。否则一封过期的撤销链接就能把一个已被封禁的账号「撤销」成正常账号。
    """
    if not email:
        return False
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            if token and not conn.execute(
                "SELECT 1 FROM email_tokens WHERE token=? AND email=? "
                "AND kind='cancel_deletion' AND used=0 AND expires_at>?", (token, email, now),
            ).fetchone():
                return False
            cur = conn.execute(
                "UPDATE user_auth SET status='active', deletion_requested_at=NULL, "
                "deletion_due_at=NULL, updated_at=? "
                "WHERE email=? AND status='pending_deletion'",
                (now, email),
            )
            if cur.rowcount and token:
                conn.execute("UPDATE email_tokens SET used=1 WHERE token=?", (token,))
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[store] cancel_account_deletion error: {e}")
        raise StoreError("account restoration unavailable") from e


def list_pending_deletions(now: Optional[int] = None, limit: int = 200) -> List[str]:
    """Candidates only; purge rechecks status and deadline under its write lock."""
    now = int(time.time()) if now is None else int(now)
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT email FROM user_auth WHERE status='pending_deletion' "
                "AND deletion_due_at IS NOT NULL AND deletion_due_at <= ? LIMIT ?",
                (now, max(1, int(limit))),
            ).fetchall()
            return [r[0] for r in rows]
    except Exception as exc:
        raise StoreError("Unable to list due account deletions") from exc


def _deleted_seat_leases(conn) -> Dict[str, Dict[str, Any]]:
    row = conn.execute("SELECT value FROM meta WHERE key='deleted.seat_leases.v1'").fetchone()
    leases = json.loads(row[0]) if row and row[0] else {}
    if not isinstance(leases, dict) or any(
        not isinstance(seed, str) or not isinstance(lease, dict)
        or type(lease.get('until')) is not int
        or lease.get('density') not in ('solo', 'shared')
        for seed, lease in leases.items()
    ):
        raise StoreError("Invalid deleted seat leases")
    return leases


def deleted_seat_lease(conn, seed: str, now: int) -> Optional[Dict[str, Any]]:
    """Anonymous occupancy: None = ordinary seed; expired leases never occupy."""
    lease = _deleted_seat_leases(conn).get(seed)
    if lease is None:
        return None
    return dict(lease) if lease['until'] > int(now) else {'expired': True}



def _deleted_paid_seats(conn, email: str, seed: str, now: int):
    """Preserve each paid tier's actual binding or unallocated reservation."""
    from utils import seat_store, seed_lifecycle

    current = conn.execute(
        "SELECT COALESCE(a.plan_type,u.plan_type),u.current_account,u.status FROM users u "
        "LEFT JOIN accounts a ON a.token=u.current_account WHERE u.seed=?", (seed,)
    ).fetchone()
    paid = seed_lifecycle._paid_orders(conn, email)
    periods = {}
    for order in paid:
        window = seed_lifecycle._order_window(order)
        if not window:
            continue
        tier = window[0]
        parsed = seed_lifecycle.parse_plan_id(order['tier_id'])
        density = parsed[1] if parsed else 'shared'
        # Allocation already supersedes a claim in the same tier; do not turn
        # that consumed claim into a second anonymous occupant.
        explicit = seat_store.for_user_tier(conn, email, tier)
        if explicit is not None:
            if not seat_store.retained(conn, explicit, email, tier, now):
                continue
            token = conn.execute('SELECT token FROM accounts WHERE account_id=?', (explicit.account_id,)).fetchone()
            if not token:
                continue
            account, density = token[0], explicit.density
        elif current and current[1] and current[0] == tier and current[2] in ('active', 'trial', 'holding'):
            account = current[1]
        else:
            row = conn.execute("SELECT value FROM meta WHERE key=?",
                               (seed_lifecycle._RESERVATION_PREFIX + order['order_id'],)).fetchone()
            if not row:
                continue
            reservation = json.loads(row[0])
            account = reservation['account']
            density = reservation['density']
            if not isinstance(account, str) or not account or density not in ('solo', 'shared'):
                raise StoreError("Invalid paid seat reservation")
        key = (tier, account)
        if key not in periods or window[2] > periods[key][1][2]:
            periods[key] = (order, window, density)
    seats = []
    for (tier, account), (order, window, density) in periods.items():
        until = window[2] + seed_lifecycle.retention_days(
            seed_lifecycle._period_days(order, window[1], window[2], paid)) * 86400
        if until > now:
            seats.append((tier, account, density, int(until)))
    return seats


def purge_due_deletions(now: Optional[int] = None, *, purged_records=None) -> int:
    """Erase due users atomically; retain financial orders and timed anonymous seats.

    ``purged_records`` is an optional in-memory receipt for cache cleanup. It is
    populated only after commit, and is never persisted alongside seat leases.
    """
    from utils import seed_lifecycle
    from secrets import token_hex

    now = int(time.time()) if now is None else int(now)
    due = list_pending_deletions(now)
    receipts = []
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            leases = _deleted_seat_leases(conn)
            changed = False
            for tombstone, lease in list(leases.items()):
                if lease['until'] <= now:
                    conn.execute("DELETE FROM users WHERE seed=?", (tombstone,))
                    del leases[tombstone]
                    changed = True
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for email in due:
                auth = conn.execute(
                    "SELECT seed,user_id FROM user_auth WHERE email=? AND status='pending_deletion' "
                    "AND deletion_due_at IS NOT NULL AND deletion_due_at<=?", (email, now)
                ).fetchone()
                if auth is None:
                    continue  # A cancellation or postponed deadline won the race.
                seed = auth[0]
                # Read paid claims before removing them: parallel tiers may
                # reserve different accounts even though users has one binding.
                paid_seats = _deleted_paid_seats(conn, email, seed, now)
                conn.execute("DELETE FROM meta WHERE key IN (SELECT ? || order_id FROM orders WHERE email=?)",
                             (seed_lifecycle._RESERVATION_PREFIX, email))
                conn.execute("UPDATE orders SET status='expired',updated_at=? WHERE email=? AND status='pending'",
                             (now, email))
                for tier, account, density, until in paid_seats:
                    tombstone = 'deleted-seat-' + token_hex(24)
                    conn.execute(
                        "INSERT INTO users(seed,plan_type,current_account,status,created_at,updated_at) "
                        "VALUES(?,?,?,'holding',?,?)", (tombstone, tier, account, now, now),
                    )
                    leases[tombstone] = {'until': until, 'density': density}
                    changed = True
                conversation_ids = [row[0] for row in conn.execute(
                    "SELECT conv_id FROM conversations WHERE seed=?", (seed,))]
                for table in ('conversations', 'usage_events', 'users'):
                    conn.execute(f"DELETE FROM {table} WHERE seed=?", (seed,))
                for table in ('trial_grants', 'trial_reservations', 'trial_windows'):
                    conn.execute(f"DELETE FROM {table} WHERE email=? OR seed=?", (email, seed))
                for table in ('user_sessions', 'email_tokens', 'notifications',
                              'notification_preferences', 'notification_state', 'communications_reads'):
                    if table in tables:
                        conn.execute(f"DELETE FROM {table} WHERE email=?", (email,))
                if 'usage_details' in tables:
                    conn.execute('DELETE FROM usage_details WHERE user_id=?', (auth[1],))
                conn.execute("DELETE FROM meta WHERE key=?", ("community-join:v1:" + auth[1],))
                conn.execute("DELETE FROM user_auth WHERE email=?", (email,))
                receipts.append({'seed': seed, 'conversation_ids': conversation_ids})
            if changed:
                conn.execute("INSERT INTO meta(key,value) VALUES('deleted.seat_leases.v1',?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (json.dumps(leases, separators=(',', ':')),))
    except Exception as exc:
        logger.error(f"[store] account purge failed: {type(exc).__name__}")
        raise StoreError("Account deletion purge failed") from exc
    if purged_records is not None:
        purged_records.extend(receipts)
    if receipts:
        logger.info(f"[store] purged {len(receipts)} deleted account(s)")
    return len(receipts)


# ------------------------------------------------------------------------ orders

_ORDER_COLS = (
    "order_id, email, tier_id, amount, status, expires_at, created_at, updated_at, "
    "payment_provider, payment_method, currency, amount_minor, duration_seconds, "
    "snapshot_tier, snapshot_density, snapshot_seat_count, catalog_version, service_start_at, verified_paid_at, "
    "payment_time_source, activation_status"
)


def _order_row_to_dict(r: tuple) -> Dict[str, Any]:
    return dict(zip(_ORDER_COLS.replace(' ', '').split(','), r))


class OrderCapacityError(StoreError):
    """A checkout cannot atomically claim a saleable seat."""


def create_order(order_id: str, email: str, tier_id: str, amount: str,
                 status: str = "pending", *, payment_provider: str = "",
                 payment_method: str = "", currency: str = "",
                 if_absent: bool = False, reserve_capacity: bool = False) -> Optional[bool]:
    """Persist an order; optionally claim its unique ID without overwriting it.

    With ``if_absent=True`` return True only to the inserting caller and False
    for an existing ID. The caller must verify ownership on a lost claim.
    The legacy default returns None and raises StoreError on duplicate IDs.
    ``reserve_capacity=True`` claims a seat through the routing predicate in the
    same BEGIN IMMEDIATE as the insert; a denial raises OrderCapacityError and
    leaves neither an order nor a reservation. Intended for new pending checkouts.
    """
    if not order_id:
        return
    now = int(time.time())
    from utils import catalog_store
    if reserve_capacity:
        from utils import seed_lifecycle
        seed_lifecycle._fleet_health()
    try:
        catalog_store.get('plus-shared-1m')
        with _WRITE_LOCK, closing(_connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                if if_absent and conn.execute('SELECT 1 FROM orders WHERE order_id=?', (order_id,)).fetchone():
                    conn.rollback()
                    return False
                if reserve_capacity:
                    from utils import plans
                    terms = plans.plan_detail(tier_id, conn=conn)
                    if not terms or not terms['listed']:
                        raise OrderCapacityError('invalid_plan')
                    amount = str(terms['price'])
                    currency = terms['currency']
                    seed_lifecycle.reserve_order_capacity(conn, order_id, email, tier_id, now)
                from utils.payment_store import order_snapshot
                snapshot = order_snapshot(tier_id, amount, conn=conn)
                conn.execute(
                    "INSERT INTO orders (order_id,email,tier_id,amount,status,created_at,updated_at,"
                    "payment_provider,payment_method,currency,amount_minor,duration_seconds,"
                    "snapshot_tier,snapshot_density,snapshot_seat_count,catalog_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (order_id, email, tier_id, amount, status, now, now, payment_provider,
                     payment_method, currency, *snapshot),
                )
                conn.commit()
                return True if if_absent else None
            except BaseException:
                conn.rollback()
                raise
    except OrderCapacityError:
        raise
    except Exception as e:
        logger.error("[store] create_order failed")
        raise StoreError("create order unavailable") from e


def activate_order(order_id: str, expires_at: int) -> bool:
    """把 pending 单置为 paid 并物化到期时间。幂等：非 pending 单不再改动。

    返回是否发生了状态流转 —— 支付回调可能重复投递，重复激活不能延长有效期。
    用单条带 ``WHERE status='pending'`` 的 UPDATE 保证原子性，避免并发回调各读各写。
    """
    if not order_id:
        return False
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "UPDATE orders SET status='paid', expires_at=?, updated_at=? "
                "WHERE order_id=? AND status='pending'",
                (int(expires_at), int(time.time()), order_id),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[store] activate_order error: {e}")
        return False


def settle_order(order_id: str, now: Optional[int] = None) -> bool:
    """Atomically stack same-owner/tier paid time and settle a pending order.

    BEGIN IMMEDIATE protects independent connections/processes as well as local
    callers. This does not verify payment: only a verified provider or explicit
    local mock settlement may call it. Failures raise; a retry never adds time
    to an already paid order.
    """
    from utils import plans, seed_lifecycle
    from utils.entitlements import _order_window
    now = int(time.time()) if now is None else int(now)
    seed_lifecycle._fleet_health()  # Resolve imports before acquiring the write lock.
    from utils import catalog_store
    try:
        catalog_store.get('plus-shared-1m')
        with _WRITE_LOCK, closing(_connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute(f'SELECT {_ORDER_COLS} FROM orders WHERE order_id=?', (order_id,)).fetchone()
                order = _order_row_to_dict(row) if row else None
                from utils.catalog_store import order_terms
                detail = order_terms(conn, order_id) if order else None
                if not order or order['status'] != 'pending' or not detail or not order['email']:
                    conn.execute('ROLLBACK')
                    return False
                if now - int(order['created_at']) >= configs.order_pending_ttl:
                    # The platform may collect after our local reservation TTL.
                    # Reclaim under the settlement transaction before granting
                    # rights; denial remains pending and asks callbacks to retry.
                    seed_lifecycle.reserve_order_capacity(
                        conn, order_id, order['email'], order['tier_id'], now)
                paid_orders = [
                    _order_row_to_dict(paid) for paid in conn.execute(
                        f"SELECT {_ORDER_COLS} FROM orders WHERE email=? AND status='paid'",
                        (order['email'],),
                    ).fetchall()
                ]
                latest = None
                for paid_order in paid_orders:
                    window = _order_window(paid_order)
                    if not window or window[0] != detail['tier']:
                        continue
                    if latest is None or window[2] > latest[1][2]:
                        latest = (paid_order, window)
                base = now
                if latest is not None:
                    paid_order, window = latest
                    expires = window[2]
                    if expires > now:
                        base = expires
                conn.execute(
                    "UPDATE orders SET status='paid', expires_at=?, updated_at=? WHERE order_id=? AND status='pending'",
                    (base + detail['days'] * 86400, now, order_id),
                )
                from utils.promotions import reconcile_paid
                reconcile_paid(conn, order['email'], now)
                conn.execute('COMMIT')
                return True
            except BaseException:
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
                raise
    except Exception as exc:
        raise StoreError('Order settlement unavailable') from exc


def list_pending_orders(limit: int = 200, strict: bool = False) -> List[Dict[str, Any]]:
    """最老的 ``pending`` 订单在前（对账扫描用）。

    单独一条按状态过滤的查询，而不是 ``list_orders`` 全表捞出再筛：订单表只会越来
    越大，而对账每轮只关心还没结清的那几十张。``strict=True`` 时查询失败抛
    :class:`StoreError` —— 「没有待对账的单」和「读不到订单表」必须可分。
    """
    try:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT {_ORDER_COLS} FROM orders WHERE status='pending' "
                "ORDER BY created_at ASC, rowid ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [_order_row_to_dict(r) for r in rows]
    except Exception:
        logger.error('[store] pending order scan unavailable')
        if strict:
            raise StoreError('Pending order scan unavailable') from None
        return []


def _transition_order(order_id: str, expected: str, new: str) -> bool:
    """``status: expected -> new`` 的原子比较并交换，返回是否由本调用完成流转。

    没有 ``WHERE status=?`` 的 UPDATE 是「读一次、写一次」，两个并发调用都会认为
    自己拿到了处置权。这里把它压成单条语句，让数据库决定谁赢。

    失败**抛** :class:`StoreError` 而不是返回 False：退款是资金操作，「别人先动了
    这张单」与「数据库挂了」必须给调用方不同的处置（前者放弃、后者重试）。
    """
    if not order_id:
        return False
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "UPDATE orders SET status=?, updated_at=? WHERE order_id=? AND status=?",
                (new, int(time.time()), order_id, expected),
            )
            return cur.rowcount > 0
    except Exception as exc:
        logger.error('[store] order transition unavailable')
        raise StoreError('Order transition unavailable') from exc


def claim_order_refund(order_id: str) -> bool:
    """``paid -> refunding``：认领一笔在途退款，同一张单只能有一笔。

    ``refunding`` 不在权益口径里（``entitlements`` 只认 ``paid``），因此认领的那一刻
    套餐即停 —— 这是刻意的：宁可让用户在退款确认期间先失去服务，也不能出现「钱已经
    退了、套餐还在」。渠道拒退时由 :func:`resolve_order_refund` 回滚成 ``paid``。

    只接受 ``paid`` 这一个前置状态：``refunding -> paid`` 的回滚路径是**无条件**的，
    若允许从 ``pending`` 进来，一次失败的退款就会把一张从未付款的单回滚成 ``paid``
    （等于白送套餐）。渠道侧已收款但本地仍是 ``pending`` 的单，先走对账/补单把它变成
    ``paid``，再退款。
    """
    return _transition_order(order_id, 'paid', 'refunding')


def resolve_order_refund(order_id: str, *, refunded: bool) -> bool:
    """``refunding -> refunded | paid``：退款有了结论。

    只有渠道确认退款完成（``succeeded``）才置 ``refunded``；渠道拒绝 / 请求失败一律
    回滚成 ``paid``，把权益还给用户。``refunded`` 是终态：它同时让这张单再也不被
    ``validate_callback`` 接受（只认 pending / paid），重复回调无法把它重新激活。
    """
    return _transition_order(order_id, 'refunding', 'refunded' if refunded else 'paid')


def expire_order(order_id: str) -> bool:
    """``pending -> expired``：把渠道明确回答「未付款」的超时单作废。

    必须是比较并交换，不能是 ``update_order_status``：对账扫到「未付款」与回调结算
    这张单可以同时发生，无条件的 UPDATE 会把一笔**已经收到钱**的单改写成 ``expired``，
    用户的套餐凭空消失。返回 False 表示这张单在扫描期间已经被别人处置过（通常是回调
    赢了），对账侧不应该再动它。
    """
    return _transition_order(order_id, 'pending', 'expired')


def reopen_order(order_id: str) -> bool:
    """``expired | failed -> pending``：重新打开一张已作废的单。

    只给一个调用方用：运营者在**渠道已经证明收到这笔钱**之后手工补单。为什么必须
    存在：作废依据的是「查询那一刻渠道说未付款」这个快照，用户在那之后仍然可能完成
    支付（支付页没关、渠道没关单），此时回调会因为订单已是终态而被拒 —— 钱收了、
    服务没开。没有这条路，这类单就只能靠改库救。

    它不能被当成「把作废单变回可结算」的通用开关：调用点必须已经拿到渠道的付款事实
    或运营者的显式确认，且必须留下审计。
    """
    if not order_id:
        return False
    return _transition_order(order_id, 'expired', 'pending') or \
        _transition_order(order_id, 'failed', 'pending')


def list_closed_orders(since: int, limit: int = 200, strict: bool = False) -> List[Dict[str, Any]]:
    """最近被作废的订单（``expired`` / ``failed``，``updated_at >= since``）。

    对账用它回答一个只可能出在「作废之后」的问题：**这张单后来是不是真的收到了钱？**
    作废依据的是查询那一刻的快照，不是永久事实。窗口 + 上限保证扫描有界：更老的终态
    单不再反复去问渠道。
    """
    try:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT {_ORDER_COLS} FROM orders WHERE status IN ('expired','failed') "
                "AND updated_at >= ? ORDER BY updated_at ASC, rowid ASC LIMIT ?",
                (int(since), max(1, int(limit))),
            ).fetchall()
        return [_order_row_to_dict(r) for r in rows]
    except Exception:
        logger.error('[store] closed order scan unavailable')
        if strict:
            raise StoreError('Closed order scan unavailable') from None
        return []


def get_order(order_id: str, strict: bool = False) -> Optional[Dict[str, Any]]:
    """Read an order; payment paths use strict=True to distinguish DB failure."""
    try:
        with _connect() as conn:
            row = conn.execute(
                f"SELECT {_ORDER_COLS} FROM orders WHERE order_id=?",
                (order_id,),
            ).fetchone()
            return _order_row_to_dict(row) if row else None
    except Exception:
        logger.error('[store] order_lookup_unavailable')
        if strict:
            raise StoreError('Order lookup unavailable') from None
        return None


def update_order_status(order_id: str, status: str) -> None:
    if not order_id:
        return
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(
                "UPDATE orders SET status=?, updated_at=? WHERE order_id=?",
                (status, int(time.time()), order_id),
            )
    except Exception as e:
        logger.error(f"[store] update_order_status error: {e}")


def list_orders(email: Optional[str] = None, strict: bool = False,
                limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """Orders for ``email``; ``None`` lists every order (admin view).

    An empty string means "a user whose email is empty", never "all users" --
    treating it as the latter would hand one caller the whole table's worth of
    entitlements. Only ``None`` widens the scope.

    ``limit`` bounds the read (newest first) for callers that only need a window
    over a table that grows forever (运营台的订单列表). 未传时行为不变：返回全部。
    """
    if email is not None and not email:
        return []
    window = f" LIMIT {max(1, int(limit))}" if limit else ""
    try:
        with _connect() as conn:
            if email is not None:
                rows = conn.execute(
                    f"SELECT {_ORDER_COLS} FROM orders WHERE email=? ORDER BY rowid DESC{window}",
                    (email,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_ORDER_COLS} FROM orders ORDER BY rowid DESC{window}"
                ).fetchall()
            return [_order_row_to_dict(r) for r in rows]
    except Exception as e:
        logger.error(f"[store] list_orders error: {e}")
        if strict:
            raise StoreError(str(e)) from e
        return []


# ------------------------------------------------------------------- trials
# Plus 免费试用的两张表。余额是钱，不是统计量，所以状态流转全部落库：
#
#   trial_grants        每个 email 一行，``total`` 发了多少次、``used`` 结算掉多少次。
#   trial_reservations  每次生成一行，``reserved`` -> ``settled`` / ``released``。
#
# 余额 = total - used - 未终结的 reserved 数。预留先占额度，成功才计 used，失败退回。
# 不做内存计数：进程重启后余额必须原样，多线程下也不能靠 GIL 侥幸。

_TRIAL_GRANT_COLS = "email, seed, tier, total, used, created_at, updated_at"


def _trial_grant_row_to_dict(r: tuple) -> Dict[str, Any]:
    return {
        "email": r[0], "seed": r[1], "tier": r[2], "total": int(r[3] or 0),
        "used": int(r[4] or 0), "created_at": r[5], "updated_at": r[6],
    }


def create_trial_grant(email: str, seed: str, tier: str, total: int) -> bool:
    """发一份试用额度。已经发过则不覆盖，返回 False（授予幂等）。

    用 ``INSERT ... ON CONFLICT DO NOTHING`` 而不是「先查再插」：注册重试和并发
    重复提交都会走到这里，读-改-写会让同一个人拿到两份额度。
    """
    if not email or total <= 0:
        return False
    now = int(time.time())
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "INSERT INTO trial_grants (email, seed, tier, total, used, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 0, ?, ?) ON CONFLICT(email) DO NOTHING",
                (email, seed, tier, int(total), now, now),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error("[store] create_trial_grant error")
        raise StoreError("create_trial_grant failed") from e


def create_user_with_trial(
    email: str,
    *,
    password_hash: str,
    seed: str,
    status: str,
    trial_tier: str,
    trial_total: int,
    trial_seconds: int = 0,
    referral_code: str = '',
) -> None:
    """注册原子 DAO：建 user_auth 行 + 发试用额度，同一事务。

    两步任一失败则整笔回滚 —— 不会出现「注册成功但没有额度」的僵尸账号，
    也不会出现「有额度但没有账号」的游离授权。

    ``user_auth`` 行以 ``INSERT OR FAIL`` 写入（主键冲突即失败）；
    ``trial_grants`` 行用与 :func:`create_trial_grant` 相同的 ``ON CONFLICT DO NOTHING``
    保留授予幂等语义，但此处赠额失败（即已存在同 email 的 grant）也视为整笔失败：
    同一 email 不能拿两份试用额度，重复注册应被拒绝在外层。

    失败时抛 :class:`StoreError`。
    """
    if not email or not seed:
        raise StoreError("create_user_with_trial: email and seed are required")
    now = int(time.time())
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO user_auth (email, password_hash, seed, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (email, password_hash, seed, status, now, now),
                )
                cur = conn.execute(
                    "INSERT INTO trial_grants (email, seed, tier, total, used, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 0, ?, ?) ON CONFLICT(email) DO NOTHING",
                    (email, seed, trial_tier, int(trial_total), now, now),
                )
                if cur.rowcount == 0:
                    # grant conflict = duplicate email grant; roll back the user row too
                    conn.execute("ROLLBACK")
                    raise StoreError("create_user_with_trial: trial grant conflict for email")
                if trial_seconds:
                    if trial_seconds != 3600 or trial_tier != 'plus':
                        raise ValueError('Unsupported trial duration or tier')
                    conn.execute('INSERT INTO trial_windows(email,seed) VALUES(?,?)', (email,seed))
                conn.execute(
                    "INSERT INTO users (seed, plan_type, current_account, status, created_at, updated_at) "
                    "VALUES (?, ?, '', 'trial', ?, ?)",
                    (seed, trial_tier, now, now),
                )
                from utils import referrals
                referrals.bind(conn, email, referral_code, now)
                conn.execute("COMMIT")
            except StoreError:
                raise
            except Exception:
                conn.execute("ROLLBACK")
                raise
    except StoreError:
        raise
    except Exception as e:
        logger.error("[store] create_user_with_trial error")
        raise StoreError("create_user_with_trial failed") from e


def get_trial_grant(email: str, strict: bool = False) -> Optional[Dict[str, Any]]:
    """该 email 的试用额度行；从未发过返回 None。

    ``strict=True`` 时查询失败抛 :class:`StoreError` —— 权益判定分不清「没发过」和
    「查不到」，把后者当成前者等于一次锁库就让所有试用用户被拒。
    """
    if not email:
        return None
    try:
        with _connect() as conn:
            row = conn.execute(
                f"SELECT {_TRIAL_GRANT_COLS} FROM trial_grants WHERE email=?", (email,)
            ).fetchone()
            return _trial_grant_row_to_dict(row) if row else None
    except Exception as e:
        logger.error("[store] get_trial_grant error")
        if strict:
            raise StoreError("get_trial_grant failed") from e
        return None


def count_open_trial_reservations(email: str, strict: bool = False) -> int:
    """尚未终结（``reserved``）的预留数 —— 已占住但还没计入 used 的那部分。"""
    if not email:
        return 0
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM trial_reservations WHERE email=? AND status='reserved'",
                (email,),
            ).fetchone()
            return int(row[0]) if row else 0
    except Exception as e:
        logger.error("[store] count_open_trial_reservations error")
        if strict:
            raise StoreError("count_open_trial_reservations failed") from e
        return 0


def reserve_trial(res_id: str, email: str, seed: str, limit: int,
                  instance_id: str = "") -> bool:
    """原子占一次试用额度：额度够且账号仍有效才插预留行。

    整个「校验账号 + 算余额 + 插行」在一条 SQL 的单事务里完成（INSERT ... SELECT ... WHERE），
    并且持 _WRITE_LOCK。三件事必须在同一条语句里做：
    1. 检查 user_auth 行的 seed / status 仍与调用方读到的一致（防止预读后账号被吊销或 seed 被轮换）；
    2. 检查余额 >= limit（防止并发四次都通过）。
    3. 检查仍无已付款订单（防止预读后付款提交，旧试用继续占额）。
    分成两步写就会有竞态；此处用 subquery 把两个条件折进 WHERE，保证原子性。

    instance_id 标记本次预留的归属进程（格式 "<pid>:<uuid>"），用于进程崩溃后的孤儿回收。
    空字符串表示调用方未传（兼容旧调用），存为 NULL，回收时不触碰（保守处理）。
    """
    if not res_id or not email:
        return False
    now = int(time.time())
    iid = instance_id if instance_id else None
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "INSERT INTO trial_reservations "
                "  (res_id, email, seed, status, instance_id, created_at, updated_at) "
                "SELECT ?, ?, ?, 'reserved', ?, ?, ? WHERE ("
                "EXISTS (SELECT 1 FROM trial_windows w WHERE w.email=? AND w.seed=? "
                "AND w.started_at IS NOT NULL AND w.expires_at>?) OR ("
                "NOT EXISTS (SELECT 1 FROM trial_windows w WHERE w.email=? AND w.seed=?) AND ("
                # 余额条件：total - used - open_reserved >= limit
                "  SELECT g.total - g.used - ("
                "    SELECT COUNT(*) FROM trial_reservations r"
                "     WHERE r.email = g.email AND r.status = 'reserved'"
                "  ) FROM trial_grants g WHERE g.email = ? AND g.seed = ? AND g.tier IN ('plus', 'pro')"
                ") >= ? )) "
                # 账号有效性二次校验：seed 和 status 必须与调用方读到的一致，
                # 防止 reserve() 读完 user_auth 到这里之间账号被吊销或 seed 被轮换。
                "AND EXISTS ("
                "  SELECT 1 FROM user_auth u"
                "   WHERE u.email = ? AND u.seed = ? AND u.status = 'active'"
                ") AND NOT EXISTS ("
                "  SELECT 1 FROM orders o WHERE o.email = ? AND o.status = 'paid'"
                ") AND NOT EXISTS (SELECT 1 FROM promotion_claims c JOIN user_auth a "
                "ON a.user_id=c.user_id WHERE a.email=? AND c.eligibility_group NOT LIKE 'referral:%') "
                "AND NOT EXISTS(SELECT 1 FROM newcomer_experience n JOIN user_auth a ON a.user_id=n.user_id WHERE a.seed=?)",
                (res_id, email, seed, iid, now, now, email, seed, now, email, seed, email, seed, int(limit), email, seed, email, email, seed),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error("[store] reserve_trial error")
        raise StoreError("reserve_trial failed") from e


def get_trial_reservation(res_id: str) -> Optional[Dict[str, Any]]:
    if not res_id:
        return None
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT res_id, email, seed, status, created_at, updated_at "
                "FROM trial_reservations WHERE res_id=?",
                (res_id,),
            ).fetchone()
            if not row:
                return None
            return {"res_id": row[0], "email": row[1], "seed": row[2], "status": row[3],
                    "created_at": row[4], "updated_at": row[5]}
    except Exception as e:
        logger.error("[store] get_trial_reservation error")
        return None


def settle_trial_reservation(res_id: str, seed: str) -> bool:
    """预留 → 已消费：置 ``settled`` 并把 ``used`` +1，两步在同一事务里。

    返回是否真的发生了流转。重复终态（回调重投 / 终止事件投递两次）第二次返回
    False 且不再扣 —— ``WHERE status='reserved'`` 保证只有一次 UPDATE 命中。

    ``seed`` 必填且在 SQL 里校验归属：预留 id 是服务端生成的，但它会随请求上下文流转，
    拿到一个 id 就能结算别人的额度不是可接受的边界。
    """
    if not res_id or not seed:
        return False
    now = int(time.time())
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE trial_reservations SET status='settled', updated_at=? "
                    "WHERE res_id=? AND status='reserved' AND seed=? "
                    "AND email IN (SELECT email FROM user_auth WHERE seed=?)",
                    [now, res_id, seed, seed],
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    return False
                row = conn.execute(
                    "SELECT email FROM trial_reservations WHERE res_id=?", (res_id,)
                ).fetchone()
                # Hour trials use the same reservation lifecycle for admission,
                # but they are time based and must never consume the legacy
                # count ledger.  Existing count grants still settle exactly once.
                conn.execute(
                    "UPDATE trial_grants SET used = used + 1, updated_at = ? "
                    "WHERE email = ? AND NOT EXISTS ("
                    "  SELECT 1 FROM trial_windows w "
                    "   WHERE w.email = trial_grants.email"
                    ")",
                    (now, row[0] if row else ""),
                )
                from utils import referrals
                referrals._success(conn, row[0], "trial:" + res_id, now)
                conn.execute("COMMIT")
                return True
            except Exception:
                conn.execute("ROLLBACK")
                raise
    except Exception as e:
        logger.error("[store] settle_trial_reservation error")
        raise StoreError("settle_trial_reservation failed") from e


def release_trial_reservation(res_id: str, seed: str) -> bool:
    """预留 → 已释放（生成失败 / 断连 / 非 2xx），额度退回余额。

    只对仍是 ``reserved`` 的行生效：已结算的不退款，避免一次成功被迟到的错误路径
    抹掉；已释放的重复调用返回 False，不产生第二次退款。

    ``seed`` 必填且在 SQL 里校验归属，防止跨账号释放。
    """
    if not res_id or not seed:
        return False
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "UPDATE trial_reservations SET status='released', updated_at=? "
                "WHERE res_id=? AND status='reserved' AND seed=? "
                "AND email IN (SELECT email FROM user_auth WHERE seed=?)",
                [int(time.time()), res_id, seed, seed],
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error("[store] release_trial_reservation error")
        raise StoreError("release_trial_reservation failed") from e


def get_orphan_instance_ids(current_instance_id: str) -> List[str]:
    """返回所有「外来」reserved 预留行的 instance_id 去重列表。

    用于孤儿回收：调用方拿到这个列表后逐一检查进程存活性，再把确认已死的 id
    传给 :func:`release_reservations_by_instance_ids` 批量释放。

    只返回 ``instance_id IS NOT NULL AND instance_id != current`` 的行；
    ``NULL`` 行（旧代码写入、未迁移）不返回，调用方不触碰它们。
    """
    if not current_instance_id:
        return []
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT instance_id FROM trial_reservations "
                "WHERE status='reserved' AND instance_id IS NOT NULL "
                "AND instance_id != ?",
                (current_instance_id,),
            ).fetchall()
            return [r[0] for r in rows]
    except Exception as e:
        logger.error("[store] get_orphan_instance_ids error")
        raise StoreError("get_orphan_instance_ids failed") from e


def release_reservations_by_instance_ids(dead_instance_ids: List[str]) -> int:
    """将归属已死进程实例的 ``reserved`` 预留行批量释放，返回释放数量。

    调用方（``trials.recover_orphan_reservations``）负责通过 PID 存活检查确认这些
    instance_id 对应的进程已死；本函数只做 SQL 更新，不做任何存活判断。
    空列表直接返回 0，不执行 SQL。
    """
    if not dead_instance_ids:
        return 0
    now = int(time.time())
    placeholders = ",".join("?" * len(dead_instance_ids))
    try:
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                f"UPDATE trial_reservations SET status='released', updated_at=? "
                f"WHERE status='reserved' AND instance_id IN ({placeholders})",
                [now, *dead_instance_ids],
            )
            return cur.rowcount
    except Exception as e:
        logger.error("[store] release_reservations_by_instance_ids error")
        raise StoreError("release_reservations_by_instance_ids failed") from e


# ------------------------------------------------------------------ email_tokens
# 邮箱验证 / 找回密码的一次性 token（kind: verify / reset）

def create_email_token(token: str, email: str, kind: str, expires_at: int) -> None:
    try:
        now = int(time.time())
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(
                "INSERT INTO email_tokens (token, email, kind, expires_at, used, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                (token, email, kind, expires_at, now),
            )
    except Exception as e:
        logger.error(f"[store] create_email_token error: {e}")


def get_email_token(token: str) -> Optional[Dict[str, Any]]:
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT token, email, kind, expires_at, used, created_at "
                "FROM email_tokens WHERE token=?",
                (token,),
            ).fetchone()
            if not row:
                return None
            return {
                "token": row[0], "email": row[1], "kind": row[2],
                "expires_at": row[3], "used": row[4], "created_at": row[5],
            }
    except Exception as e:
        logger.error(f"[store] get_email_token error: {e}")
        return None


def mark_email_token_used(token: str) -> None:
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("UPDATE email_tokens SET used=1 WHERE token=?", (token,))
    except Exception as e:
        logger.error(f"[store] mark_email_token_used error: {e}")


# ------------------------------------------------------------------ conversations

def upsert_conversation(conv_id: str, seed: str, account: Optional[str],
                        title: Optional[str], create_time: Optional[str],
                        update_time: Optional[str]) -> None:
    if not conv_id or not seed:
        return
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(
                """
                INSERT INTO conversations (conv_id, seed, account, title, create_time, update_time)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(conv_id) DO UPDATE SET
                    seed=excluded.seed,
                    account=excluded.account,
                    title=excluded.title,
                    update_time=excluded.update_time
                """,
                (conv_id, seed, account, title, create_time, update_time),
            )
    except Exception as e:
        logger.error(f"[store] upsert_conversation error: {e}")


def list_seed_conversations(seed: str) -> List[Dict[str, Any]]:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT conv_id, seed, account, title, create_time, update_time "
                "FROM conversations WHERE seed=? ORDER BY update_time DESC",
                (seed,),
            ).fetchall()
            return [{
                "conv_id": r[0], "seed": r[1], "account": r[2], "title": r[3],
                "create_time": r[4], "update_time": r[5],
            } for r in rows]
    except Exception as e:
        logger.error(f"[store] list_seed_conversations error: {e}")
        return []


def delete_conversation(conv_id: str) -> None:
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("DELETE FROM conversations WHERE conv_id=?", (conv_id,))
    except Exception as e:
        logger.error(f"[store] delete_conversation error: {e}")


def replace_conversations(rows: List[tuple]) -> None:
    """Atomically rebuild the conversations table from (conv_id, seed, account, title,
    create_time, update_time) tuples."""
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("DELETE FROM conversations")
            conn.executemany(
                "INSERT INTO conversations (conv_id, seed, account, title, create_time, update_time) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
    except Exception as e:
        logger.error(f"[store] replace_conversations error: {e}")


def all_conversations() -> List[Dict[str, Any]]:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT conv_id, seed, account, title, create_time, update_time "
                "FROM conversations"
            ).fetchall()
            return [{
                "conv_id": r[0], "seed": r[1], "account": r[2], "title": r[3],
                "create_time": r[4], "update_time": r[5],
            } for r in rows]
    except Exception as e:
        logger.error(f"[store] all_conversations error: {e}")
        return []


# ------------------------------------------------------------------------ proxies

def list_proxies() -> List[Dict[str, Any]]:
    try:
        with _connect() as conn:
            rows = conn.execute("SELECT name, proxy_url, group_size, created_at FROM proxies ORDER BY rowid").fetchall()
            return [{"name": r[0], "proxy_url": r[1], "group_size": r[2], "created_at": r[3]} for r in rows]
    except Exception as e:
        logger.error(f"[store] list_proxies error: {e}")
        return []


def save_proxies(proxies: List[Dict[str, Any]]) -> None:
    """Full replace of the proxies table (cold path)."""
    now = int(time.time())
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute("DELETE FROM proxies")
            for p in proxies or []:
                if not p or not p.get("proxy_url"):
                    continue
                conn.execute(
                    "INSERT INTO proxies (name, proxy_url, group_size, created_at) VALUES (?, ?, ?, ?)",
                    (p.get("name") or p.get("proxy_url"), p.get("proxy_url"),
                     int(p.get("group_size") or 25), now),
                )
    except Exception as e:
        logger.error(f"[store] save_proxies error: {e}")


# ------------------------------------------------------------------- usage events

def add_usage_event(seed: str, account: str, kind: str) -> None:
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(
                "INSERT INTO usage_events (seed, account, kind, created_at) VALUES (?, ?, ?, ?)",
                (seed, account, kind, int(time.time())),
            )
    except Exception as e:
        logger.error(f"[store] add_usage_event error: {e}")


def query_usage(since: int = 0) -> List[Dict[str, Any]]:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT seed, account, kind, created_at FROM usage_events WHERE created_at >= ? ORDER BY created_at",
                (since,),
            ).fetchall()
            return [{"seed": r[0], "account": r[1], "kind": r[2], "created_at": r[3]} for r in rows]
    except Exception as e:
        logger.error(f"[store] query_usage error: {e}")
        return []


def add_usage_events(events: List[tuple]) -> None:
    """Batch-insert usage events (seed, account, kind, created_at)."""
    if not events:
        return
    try:
        with _WRITE_LOCK, _connect() as conn:
            conn.executemany(
                "INSERT INTO usage_events (seed, account, kind, created_at) VALUES (?, ?, ?, ?)",
                events,
            )
    except Exception as e:
        logger.error(f"[store] add_usage_events error: {e}")


def query_usage_count(seed: Optional[str] = None, account: Optional[str] = None,
                      since: int = 0) -> int:
    """Aggregated usage count (per seed or per account, or total when both empty)."""
    try:
        with _connect() as conn:
            if seed:
                row = conn.execute(
                    "SELECT COUNT(*) FROM usage_events WHERE seed=? AND created_at>=?",
                    (seed, since),
                ).fetchone()
            elif account:
                identity = conn.execute('SELECT account_id FROM accounts WHERE token=?', (account,)).fetchone()
                row = conn.execute(
                    "SELECT COUNT(*) FROM usage_events WHERE account IN (?,?) AND created_at>=?",
                    (account, identity[0] if identity else account, since),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM usage_events WHERE created_at>=?", (since,),
                ).fetchone()
            return row[0] if row else 0
    except Exception as e:
        logger.error(f"[store] query_usage_count error: {e}")
        return 0


def query_seed_usage(seed: str, since: int = 0, limit: int = 500) -> List[Dict[str, Any]]:
    """Return bounded, seed-scoped usage events without internal identifiers."""
    if not seed or limit <= 0:
        return []
    limit = min(int(limit), 500)
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT kind, created_at FROM usage_events "
                "WHERE seed=? AND created_at>=? ORDER BY created_at DESC LIMIT ?",
                (seed, int(since), limit),
            ).fetchall()
            return [{"kind": r[0], "created_at": r[1]} for r in rows]
    except Exception as e:
        logger.error(f"[store] query_seed_usage error: {e}")
        return []


def query_seed_usage_daily(seed: str, since: int = 0,
                           strict: bool = False) -> List[Dict[str, Any]]:
    """Return seed-scoped usage counts grouped by local date and raw kind.

    ``strict=True`` 给「页面要区分『没有记录』与『读不到记录』」的调用方用：
    读失败时抛 :class:`StoreError`。默认 ``False`` 保持既有调用方的行为不变
    （空列表），因为多数调用方只做聚合统计，把故障当空数据不影响它们的结论；
    但页面不行 —— 一次锁库会让页面说「你还没有使用记录」，那是把故障说成用户的处境。
    """
    if not seed:
        return []
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT strftime('%Y-%m-%d', created_at, 'unixepoch', 'localtime') AS day, "
                "kind, COUNT(*) FROM usage_events "
                "WHERE seed=? AND created_at>=? "
                "GROUP BY day, kind ORDER BY day DESC, kind",
                (seed, int(since)),
            ).fetchall()
            return [{"date": r[0], "kind": r[1], "count": r[2]} for r in rows]
    except Exception as e:
        logger.error(f"[store] query_seed_usage_daily error: {e}")
        if strict:
            raise StoreError("usage lookup unavailable") from e
        return []


# --------------------------------------------------------- migration / full load

def migrate(
    token_list: List[str],
    error_token_list: List[str],
    seed_map: Dict[str, Any],
    conversation_map: Dict[str, Any],
    refresh_map: Dict[str, Any],
    fp_map: Dict[str, Any],
    routing_config: Dict[str, Any],
) -> None:
    """One-shot JSON -> SQLite migration. Idempotent via the ``migrated`` meta flag."""
    init_db()
    if is_migrated():
        return
    now = int(time.time())
    try:
        with _WRITE_LOCK, _connect() as conn:
            error_set = set(error_token_list or [])
            bindings = (routing_config or {}).get("bindings", {})
            account_meta = (routing_config or {}).get("account_meta", {})

            for token in token_list or []:
                fp = fp_map.get(token, {}) or {}
                refresh_info = refresh_map.get(token, {}) or {}
                binding = bindings.get(token, {}) or {}
                meta = account_meta.get(token, {}) or {}
                conn.execute(
                    """
                    INSERT OR REPLACE INTO accounts
                        (token, token_type, plan_type, real_email, nickname, status,
                         proxy_name, proxy_url, group_name, impersonate, user_agent, note,
                         refresh_info, fingerprint, last_health_check, created_at, updated_at)
                    VALUES (?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                    """,
                    (
                        token,
                        detect_token_type(token),
                        "unhealthy" if token in error_set else "healthy",
                        binding.get("proxy_name"),
                        binding.get("proxy_url") or fp.get("proxy_url"),
                        binding.get("group"),
                        fp.get("impersonate"),
                        fp.get("user-agent"),
                        meta.get("note", binding.get("note", "")),
                        json.dumps(refresh_info, ensure_ascii=False) if refresh_info else None,
                        json.dumps(fp, ensure_ascii=False) if fp else None,
                        now, now,
                    ),
                )

            # Error tokens absent from token_list (defensive: keep their status).
            for token in error_set:
                if token in (token_list or []):
                    continue
                conn.execute(
                    """
                    INSERT OR REPLACE INTO accounts
                        (token, token_type, status, created_at, updated_at)
                    VALUES (?, ?, 'unhealthy', ?, ?)
                    """,
                    (token, detect_token_type(token), now, now),
                )

            # users + conversations from seed_map / conversation_map.
            for seed, entry in (seed_map or {}).items():
                if not isinstance(entry, dict):
                    continue
                account = entry.get("token", "") or ""
                conn.execute(
                    "INSERT OR REPLACE INTO users (seed, plan_type, current_account, status, created_at, updated_at) "
                    "VALUES (?, NULL, ?, 'active', ?, ?)",
                    (seed, account, now, now),
                )
                for conv_id in entry.get("conversations", []) or []:
                    c = (conversation_map or {}).get(conv_id, {}) or {}
                    conn.execute(
                        "INSERT OR REPLACE INTO conversations (conv_id, seed, account, title, create_time, update_time) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (conv_id, seed, account, c.get("title"), c.get("create_time"), c.get("update_time")),
                    )

            # Proxies from routing_config.
            for p in (routing_config or {}).get("proxies", []) or []:
                if not p or not p.get("proxy_url"):
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO proxies (name, proxy_url, group_size, created_at) VALUES (?, ?, ?, ?)",
                    (p.get("name") or p.get("proxy_url"), p.get("proxy_url"),
                     int(p.get("group_size") or 25), now),
                )

            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('migrated', '1')"
            )
        logger.info(
            f"[store] migrated JSON -> SQLite: {len(token_list or [])} accounts, "
            f"{len(seed_map or {})} users"
        )
    except Exception as e:
        logger.error(f"[store] migrate failed: {e}")


def load_all() -> Dict[str, Any]:
    """Reconstruct the in-memory account-domain structures from SQLite.

    Returns a dict with the same keys/names used by ``utils.globals`` so the caller
    can assign them back verbatim:
      token_list, error_token_list, refresh_map, fp_map, routing_config, seed_map,
      conversation_map.

    ``token_list`` holds one entry per **account** -- duplicate rows describing one
    account (rotated cookies, ``plan_type=unknown`` leftovers) collapse into a single
    pool candidate. The other maps stay keyed per row: they describe credentials.
    """
    result = {
        "token_list": [],
        "error_token_list": [],
        "refresh_map": {},
        "fp_map": {},
        "routing_config": {"proxies": [], "groups": [], "bindings": {}, "account_meta": {}, "updated_at": None},
        "seed_map": {},
        "conversation_map": {},
    }
    try:
        with _connect() as conn:
            rows = [
                _account_row_to_dict(r, _ACCOUNT_SELECT_COLS)
                for r in conn.execute(
                    f"SELECT {', '.join(_ACCOUNT_SELECT_COLS)} FROM accounts ORDER BY rowid"
                ).fetchall()
            ]
            bindings = {}
            account_meta = {}
            for row in rows:
                token = row["token"]
                if row["status"] == "unhealthy":
                    result["error_token_list"].append(token)
                refresh_info = row["refresh_info"]
                if refresh_info:
                    try:
                        result["refresh_map"][token] = json.loads(refresh_info)
                    except Exception:
                        pass
                fingerprint = row["fingerprint"]
                if fingerprint:
                    try:
                        result["fp_map"][token] = json.loads(fingerprint)
                    except Exception:
                        pass
                binding = {}
                if row["proxy_name"] or row["proxy_url"] or row["group_name"]:
                    binding = {
                        "proxy_name": row["proxy_name"],
                        "proxy_url": row["proxy_url"],
                        "group": row["group_name"],
                    }
                bindings[token] = binding
                if row["note"]:
                    account_meta[token] = {"note": row["note"]}
            # One pool entry per account: a rotated cookie or a ``plan_type=unknown``
            # leftover must not take a share of traffic just because it left a row
            # behind. Every other map above stays keyed per row -- they describe
            # credentials, and a non-representative row's metadata is still evidence.
            for row in dedupe_accounts(rows):
                result["token_list"].append(row["token"])
            result["routing_config"]["bindings"] = bindings
            result["routing_config"]["account_meta"] = account_meta

            proxies = conn.execute("SELECT name, proxy_url, group_size FROM proxies ORDER BY rowid").fetchall()
            result["routing_config"]["proxies"] = [
                {"id": f"proxy-{i + 1}", "name": p[0], "proxy_url": p[1]} for i, p in enumerate(proxies)
            ]

            users = conn.execute("SELECT seed, plan_type, current_account, status FROM users ORDER BY rowid").fetchall()
            for seed, plan_type, account, status in users:
                result["seed_map"][seed] = {
                    "token": account, "plan_type": plan_type, "status": status, "conversations": []
                }

            convs = conn.execute("SELECT conv_id, seed, account, title, create_time, update_time FROM conversations").fetchall()
            for conv_id, seed, account, title, create_time, update_time in convs:
                result["conversation_map"][conv_id] = {
                    "id": conv_id, "title": title, "create_time": create_time, "update_time": update_time,
                    "account": account,
                }
                entry = result["seed_map"].get(seed)
                if entry and conv_id not in entry["conversations"]:
                    entry["conversations"].append(conv_id)
    except Exception as e:
        logger.error(f"[store] load_all error: {e}")
    return result


# ------------------------------------------------------------------ notifications
# 站内信（INTERFACE_DESIGN §3.7，工作项 W5-D）。三张表，各管一件事：
#
#   notifications             事件本身（append-only）。写入口只有一个 ——
#                             ``record_notification()``：支付、分配、生命周期、
#                             安全动作这些**触发源**由各自的波次接上。
#   notification_preferences  每个类别一个开关（§3.7「每类可单独关闭」）。
#   notification_state        每个账号一个已读**水位**（§3.7「一个未读点」）。
#
# 已读刻意做成水位而不是「每条一个已读位」：需求只要一个未读点，逐条已读位会把
# 这个语义拆成 N 个可以互相矛盾的状态，而且每读一次要写 N 行。
#
# 类别是**闭集**：这就是「营销内容不进站内信」的实现方式 —— 没有类别可以让它落地。
# kind 是开放的（以后的波次会加事件），但必须是小写 slug；未知 kind 必须显式声明
# 类别。正文一个字都不在这里 —— 文案由渲染层按 kind 派生（见 gateway.notifications），
# 因此 token、账号标识、节点标识与上游原文在库里根本没有位置。

NOTIFICATION_CATEGORIES = ("transaction", "entitlement", "service", "security")

# kind -> 类别。放进这张表的 kind 同时被渲染层用来选文案，两边共用同一个键集。
NOTIFICATION_KINDS = {
    "entitlement_adjusted": "entitlement",
    "refund_offline_recorded": "transaction",
    "refund_failed": "transaction",
    "refund_verification_pending": "transaction",
    "payment_succeeded": "transaction",
    "payment_pending": "transaction",
    "payment_unfinished": "transaction",
    "refund_processing": "transaction",
    "refund_resolved": "transaction",
    "fulfilment_pending": "transaction",
    "expiry_reminder": "entitlement",
    "expiry_today": "entitlement",
    "expiry_ended": "entitlement",
    "retention_ending": "entitlement",
    "service_outage": "service",
    "service_maintenance": "service",
    "new_device_login": "security",
    "security_change": "security",
}

_KIND_HEAD = "abcdefghijklmnopqrstuvwxyz"
_KIND_ALPHABET = _KIND_HEAD + "0123456789_"
_KIND_MAX_LEN = 40
_SUBJECT_TYPE_MAX_LEN = 20
_SUBJECT_ID_MAX_LEN = 120
_DEDUPE_KEY_MAX_LEN = 160
_FACTS_MAX_LEN = 2000

_NOTIF_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notifications (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    email        TEXT NOT NULL,
    category     TEXT NOT NULL,
    kind         TEXT NOT NULL,
    subject_type TEXT NOT NULL DEFAULT '',
    subject_id   TEXT NOT NULL DEFAULT '',
    occurred_at  INTEGER NOT NULL,
    dedupe_key   TEXT NOT NULL DEFAULT '',
    facts        TEXT,
    created_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_notifications_email
    ON notifications(email, occurred_at);
-- 幂等键按账号去重：同一件事被重投（回调重放、提醒重复生成）只留一条。
-- 空键不参与（部分索引），因为「没给键」和「给了同一个键」是两回事。
CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_dedupe
    ON notifications(email, dedupe_key) WHERE dedupe_key <> '';

CREATE TABLE IF NOT EXISTS notification_preferences (
    email      TEXT NOT NULL,
    category   TEXT NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    updated_at INTEGER,
    PRIMARY KEY (email, category)
);

CREATE TABLE IF NOT EXISTS notification_state (
    email      TEXT PRIMARY KEY,
    read_at    INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER
);
"""

_NOTIF_COLS = ("id, category, kind, subject_type, subject_id, occurred_at, dedupe_key, "
               "facts, created_at")

_NOTIF_SCHEMA_PATH: Optional[str] = None
_NOTIF_SCHEMA_LOCK = threading.Lock()


def _ensure_notification_schema() -> None:
    """建表（幂等）。第一次碰到某个库路径时执行一次，之后短路。

    刻意**不**塞进 ``init_db()``：那是既有函数（本工作项不得改动），而
    ``CREATE TABLE IF NOT EXISTS`` 本来就是自足的。也刻意**不**取
    ``_WRITE_LOCK``：写路径持锁后会调用本函数，而 ``threading.Lock`` 不可重入，
    嵌套获取就是死锁。缓存按库路径记忆 —— 测试夹具会给 ``_DB_PATH`` 换路径，
    只记一个布尔量会在第二个库上少建三张表。
    """
    global _NOTIF_SCHEMA_PATH
    path = _db_path()
    if _NOTIF_SCHEMA_PATH == path:
        return
    with _NOTIF_SCHEMA_LOCK:
        if _NOTIF_SCHEMA_PATH == path:
            return
        with closing(_connect()) as conn:
            conn.executescript(_NOTIF_SCHEMA_SQL)
        _NOTIF_SCHEMA_PATH = path


def _bounded_kind(kind: Any) -> bool:
    """kind 必须是 ``^[a-z][a-z0-9_]*$`` 且不超长 —— 自由文本进不了库。"""
    if not isinstance(kind, str) or not 0 < len(kind) <= _KIND_MAX_LEN:
        return False
    if kind[0] not in _KIND_HEAD:
        return False
    return all(ch in _KIND_ALPHABET for ch in kind)


def _notification_row_to_dict(row: tuple) -> Dict[str, Any]:
    facts: Dict[str, Any] = {}
    raw = row[7]
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                facts = parsed
        except Exception:
            facts = {}
    return {
        "id": row[0], "category": row[1], "kind": row[2], "subject_type": row[3],
        "subject_id": row[4], "occurred_at": row[5], "dedupe_key": row[6],
        "facts": facts, "created_at": row[8],
    }


def record_notification(email: str, kind: str, *, category: Optional[str] = None,
                        subject_type: str = "", subject_id: str = "",
                        facts: Optional[Dict[str, Any]] = None,
                        occurred_at: Optional[int] = None,
                        dedupe_key: str = "") -> bool:
    """写一条站内信事件；返回是否落库（``dedupe_key`` 重复时返回 False）。

    只接受有界输入：类别必须是四个闭集之一（kind 已知时由 :data:`NOTIFICATION_KINDS`
    推出，未知 kind 必须显式传类别），kind 必须是小写 slug，主体与幂等键都截断到有界
    长度，``facts`` 超长直接丢弃（宁可不带参数，也不让一条通知把行撑爆）。

    失败不抛：写站内信是支付回调、分配、安全动作这些路径上的**附加物**，为了一条
    消息让一次已经收款成功的回调失败是本末倒置。调用方若需要「必须记下」，
    那件事本来就不该只靠通知表达。
    """
    if not email or not _bounded_kind(kind):
        return False
    resolved = category or NOTIFICATION_KINDS.get(kind) or ""
    if resolved not in NOTIFICATION_CATEGORIES:
        return False
    payload = None
    if facts:
        try:
            encoded = json.dumps(facts, ensure_ascii=False, sort_keys=True)
        except Exception:
            encoded = ""
        payload = encoded if 0 < len(encoded) <= _FACTS_MAX_LEN else None
    occurred = int(time.time()) if occurred_at is None else int(occurred_at)
    try:
        _ensure_notification_schema()
        with _WRITE_LOCK, _connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO notifications "
                "(email, category, kind, subject_type, subject_id, occurred_at, "
                " dedupe_key, facts, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (email, resolved, kind, (subject_type or "")[:_SUBJECT_TYPE_MAX_LEN],
                 (subject_id or "")[:_SUBJECT_ID_MAX_LEN], occurred,
                 (dedupe_key or "")[:_DEDUPE_KEY_MAX_LEN], payload, int(time.time())),
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"[store] record_notification error: {e}")
        return False


def list_notifications(email: str, limit: int = 100, strict: bool = False) -> List[Dict[str, Any]]:
    """该账号的事件，最新的在前。按 email 取是**授权边界的一部分**：调用方不需要
    自己过滤别人的行。``strict=True`` 时查询失败抛 :class:`StoreError` ——
    「没有通知」与「读不到通知」在页面上必须是两句话（INTERFACE_DESIGN §3.11）。"""
    if not email:
        return []
    try:
        _ensure_notification_schema()
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT {_NOTIF_COLS} FROM notifications WHERE email=? "
                "ORDER BY occurred_at DESC, id DESC LIMIT ?",
                (email, max(1, int(limit))),
            ).fetchall()
        return [_notification_row_to_dict(r) for r in rows]
    except Exception as e:
        logger.error(f"[store] list_notifications error: {e}")
        if strict:
            raise StoreError(str(e)) from e
        return []


def notification_preferences(email: str, strict: bool = False) -> Dict[str, bool]:
    """四个类别的开关；没有行 = 默认全开（关闭是用户的显式动作，不是默认值）。"""
    prefs = {category: True for category in NOTIFICATION_CATEGORIES}
    if not email:
        return prefs
    try:
        _ensure_notification_schema()
        with _connect() as conn:
            rows = conn.execute(
                "SELECT category, enabled FROM notification_preferences WHERE email=?",
                (email,),
            ).fetchall()
        for category, enabled in rows:
            if category in prefs:
                prefs[category] = bool(enabled)
        return prefs
    except Exception as e:
        logger.error(f"[store] notification_preferences error: {e}")
        if strict:
            raise StoreError(str(e)) from e
        return prefs


def set_notification_preferences(email: str, prefs: Dict[str, bool],
                                 now: Optional[int] = None) -> int:
    """写开关，一次事务写完；返回写入的类别数。未知类别被忽略（不新建类别）。"""
    if not email:
        return 0
    wanted = {c: bool(v) for c, v in (prefs or {}).items() if c in NOTIFICATION_CATEGORIES}
    if not wanted:
        return 0
    now = int(time.time()) if now is None else int(now)
    try:
        _ensure_notification_schema()
        with _WRITE_LOCK, _connect() as conn:
            conn.executemany(
                "INSERT INTO notification_preferences (email, category, enabled, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(email, category) DO UPDATE SET "
                "enabled=excluded.enabled, updated_at=excluded.updated_at",
                [(email, category, 1 if enabled else 0, now)
                 for category, enabled in wanted.items()],
            )
        return len(wanted)
    except Exception as e:
        logger.error(f"[store] set_notification_preferences error: {e}")
        return 0


def notification_read_at(email: str, strict: bool = False) -> int:
    """已读水位（unix 秒）；从未读过返回 0。"""
    if not email:
        return 0
    try:
        _ensure_notification_schema()
        with _connect() as conn:
            row = conn.execute(
                "SELECT read_at FROM notification_state WHERE email=?", (email,)
            ).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception as e:
        logger.error(f"[store] notification_read_at error: {e}")
        if strict:
            raise StoreError(str(e)) from e
        return 0


def mark_notifications_read(email: str, now: Optional[int] = None) -> bool:
    """把已读水位推到 ``now``。只前进不后退 —— 时钟回拨或重复点击不该让已经读过的
    条目重新变成未读。"""
    if not email:
        return False
    now = int(time.time()) if now is None else int(now)
    try:
        _ensure_notification_schema()
        with _WRITE_LOCK, _connect() as conn:
            conn.execute(
                "INSERT INTO notification_state (email, read_at, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(email) DO UPDATE SET "
                "read_at=MAX(read_at, excluded.read_at), updated_at=excluded.updated_at",
                (email, now, now),
            )
        return True
    except Exception as e:
        logger.error(f"[store] mark_notifications_read error: {e}")
        return False


def settle_verified_payment(receipt, now: Optional[int] = None) -> bool:
    """Persist an adapter-verified money fact independently of account delivery."""
    from utils.payment_store import settle
    return settle(receipt, now=now)


def get_payment_receipt(provider: str, transaction_id: str) -> Optional[Dict[str, Any]]:
    """Read a durable receipt on a fresh connection; failures are explicit."""
    from utils.payment_store import get_receipt
    return get_receipt(provider, transaction_id)
