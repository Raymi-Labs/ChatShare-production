"""Stable account/workspace keys and durable protection facts (single worker).

Only inventory accounts persist. Unknown compatibility tokens stay process-local.
No credentials, email addresses or upstream response bodies are stored here.
"""
from contextlib import closing, contextmanager
from contextvars import ContextVar
import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from utils import store

_READ_SNAPSHOT = ContextVar('protection_read_snapshot', default=None)


@contextmanager
def read_snapshot(conn):
    """Read-only inventory projection; never shared between requests or writers."""
    identities = {}
    for raw in conn.execute('SELECT token,account_id,real_email,refresh_info FROM accounts'):
        row = dict(zip(('token', 'account_id', 'real_email', 'refresh_info'), raw))
        identity = store.account_identity_key(row)
        if identity.startswith('token:'):
            identity = 'inventory:' + row['account_id']
        identities[row['token']] = 'protection:' + hashlib.sha256(identity.encode()).hexdigest()
    values = dict(conn.execute("SELECT key,value FROM meta WHERE key LIKE 'antiban.v2.%'"))
    marker = _READ_SNAPSHOT.set((identities, values))
    try:
        yield
    finally:
        _READ_SNAPSHOT.reset(marker)


_aliases = {}
_identity_lock = threading.Lock()
_identity_connection = None
_identity_database = None
_identity_version = None
_identities = {}


def keys(tokens):
    """Resolve membership once per committed DB version, never cache authorization.

    A dedicated read-only connection's data_version changes for writes from any
    other connection (including maintenance and operator processes). This avoids
    both per-credential reconnects and TTL windows after identity changes. Health,
    leases, revocation and cooldown reads still use their live authoritative paths.
    """
    cached = _READ_SNAPSHOT.get()
    if cached is not None:
        return {token: cached[0].get(token, token) for token in tokens}
    global _identity_connection, _identity_database, _identity_version, _identities
    database = store._db_path()
    with _identity_lock:
        try:
            if _identity_database != database or _identity_connection is None:
                if _identity_connection is not None:
                    _identity_connection.close()
                _identity_connection = sqlite3.connect(
                    Path(database).resolve().as_uri() + '?mode=ro', uri=True,
                    check_same_thread=False, isolation_level=None, timeout=3)
                _identity_database, _identity_version = database, None
            version = _identity_connection.execute('PRAGMA data_version').fetchone()[0]
            if version != _identity_version:
                identities = {}
                columns = ('token', 'account_id', 'real_email', 'refresh_info')
                for raw in _identity_connection.execute(
                        'SELECT token,account_id,real_email,refresh_info FROM accounts'):
                    row = dict(zip(columns, raw))
                    identity = store.account_identity_key(row)
                    if identity.startswith('token:'):
                        identity = 'inventory:' + row['account_id']
                    identities[row['token']] = 'protection:' + hashlib.sha256(identity.encode()).hexdigest()
                _identities, _identity_version = identities, version
                _aliases.update(((database, token), identity) for token, identity in identities.items())
            return {token: (token if not token or token.startswith('protection:') else
                            _identities.get(token, _aliases.get((database, token), token)))
                    for token in tokens}
        except sqlite3.Error as exc:
            if _identity_connection is not None:
                _identity_connection.close()
            _identity_connection, _identity_version = None, None
            _identities = {}
            raise store.StoreError('account identity lookup unavailable') from exc


def key(token: str) -> str:
    if not token or token.startswith('protection:'):
        return token
    return keys((token,))[token]


def read(token: str, family: str) -> dict:
    identity = key(token)
    if not identity.startswith('protection:'):
        return {}
    name = 'antiban.v2.' + family + '.' + identity
    cached = _READ_SNAPSHOT.get()
    raw = cached[1].get(name) if cached is not None else store.get_meta(name, strict=True)
    return json.loads(raw) if raw else {}


def write(token: str, family: str, value: dict) -> None:
    identity = key(token)
    if not identity.startswith('protection:'):
        return
    name = 'antiban.v2.' + family + '.' + identity
    # The legacy set_meta swallows write errors. Protection must not claim a
    # durable cooldown if SQLite rejected the write.
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (name, json.dumps(value, separators=(',', ':'))))
