"""Opaque host-bound chat sessions subordinate to registered website devices.

Upstream socket capabilities stay in session-bound server-only reference rows.
Every authorization reads the current user, device, paid entitlement and seat generation from one SQLite snapshot.
HTTP callers own CSRF/Origin, trusted Host extraction and host-only cookies.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from utils.request_timing import timed
import hashlib
import hmac
import secrets
import sqlite3
import time
from typing import TypedDict

from utils import configs, entitlement_store, seat_store, store

EXCHANGE_SECONDS = 60


class ChatContext(TypedDict):
    user_id: str
    entitlement_id: str
    tier: str
    account_id: str
    generation: int


def migrate(conn) -> None:
    """Idempotent, additive tables; caller controls the local transaction."""
    for table, digest in (("chat_exchanges", "code_digest"), ("chat_sessions", "session_digest")):
        # Both identifiers are constants above, never user input.
        extra = ", nonce_digest TEXT NOT NULL" if table == "chat_exchanges" else ""
        conn.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
            {digest} TEXT PRIMARY KEY,
            sid TEXT NOT NULL,
            user_id TEXT NOT NULL,
            entitlement_id TEXT NOT NULL,
            account_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            pw_version INTEGER NOT NULL,
            host TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
            {extra}
        )''')

    conn.execute('''CREATE TABLE IF NOT EXISTS chat_socket_refs (
        reference_digest TEXT PRIMARY KEY, session_digest TEXT NOT NULL,
        host TEXT NOT NULL, upstream_url TEXT NOT NULL,
        created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
    )''')


@contextmanager
def _transaction(*, write=False):
    try:
        with closing(store._connect()) as conn:
            migrate(conn)
            conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
    except sqlite3.Error as exc:
        raise store.StoreError('Chat authorization storage unavailable') from exc


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _text(value, *, minimum=1):
    return isinstance(value, str) and minimum <= len(value) <= 512


def _tier(host: str) -> str | None:
    """Only exact, unambiguous server-configured hosts can select a tier."""
    mapping = getattr(configs, 'chat_hosts', None)
    if not _text(host) or not isinstance(mapping, dict):
        return None
    matches = [tier for tier, value in mapping.items() if value == host and tier in ('free', 'plus', 'pro')]
    return matches[0] if len(matches) == 1 else None


def _live_context(conn, sid, eid, host, now, *, trial_account=None, new_entry=False):
    tier = _tier(host)
    if tier is None:
        return None
    row = conn.execute('''SELECT a.email,a.user_id,a.seed,a.status,a.pw_version,
        s.created_at,s.expires_at,s.revoked_at FROM user_sessions s
        JOIN user_auth a ON a.email=s.email WHERE s.sid=?''', (sid,)).fetchone()
    if (not row or row[3] != 'active' or row[7] is not None
            or type(row[5]) is not int or type(row[6]) is not int
            or not row[5] <= now < row[6]):
        return None
    email, uid, seed, status, pw_version, _, device_expiry, _ = row
    if type(pw_version) is not int or pw_version < 1:
        return None
    if eid == 'free':
        if tier != 'free':
            return None
        from utils import free_access
        mount = free_access.live(conn, uid, now, new_entry=new_entry)
        if not mount:
            return None
        return {'user_id': uid, 'entitlement_id': eid, 'tier': tier,
                'account_id': mount.account_id, 'generation': mount.generation}, pw_version, device_expiry
    from utils import test_access
    if eid in test_access.EIDS:
        grant = test_access.live(conn, uid, eid, now, new_entry=new_entry)
        if not grant or test_access.EIDS[eid] != tier:
            return None
        return {'user_id': uid, 'entitlement_id': eid, 'tier': tier,
                'account_id': grant.account_id, 'generation': grant.generation}, pw_version, device_expiry
    from utils import promotions
    if eid in promotions.EIDS:
        if promotions.EIDS[eid] != tier:
            return None
        mount = promotions.live(conn, uid, eid, now, new_entry=new_entry)
        if not mount or mount.expires_at <= now:
            return None
        return {'user_id': uid, 'entitlement_id': eid, 'tier': tier,
                'account_id': mount.account_id, 'generation': mount.generation}, pw_version, device_expiry
    if eid == 'trial':
        grant = conn.execute('SELECT tier,total,used FROM trial_grants WHERE email=? AND seed=?',
                             (email, seed)).fetchone()
        if not grant or grant[0] != tier or grant[1] <= 0:
            return None
        from utils import trial_window
        window = trial_window.get(conn, email, seed)
        if new_entry and window is not None and not trial_window.available(window, now, pending=True):
            return None
        if new_entry and ((window is None and grant[1] <= grant[2]) or conn.execute(
                "SELECT 1 FROM orders WHERE email=? AND status='paid' LIMIT 1", (email,)).fetchone()):
            return None
        if trial_account is None:
            from utils.seed_lifecycle import _candidate_denial
            # Trial mounts consume no formal Seat or checkout claim, including
            # on full shared accounts. Reuse the pool's exclusive/health policy.
            candidates = trial_window.candidates(conn, tier, now)
            trial_account = next((aid for aid, token in candidates if not _candidate_denial(
                conn, token, tier, seed, 0, 'shared', now, trial=True)), None)
        if not trial_account:
            return None
        account = conn.execute('SELECT plan_type,status,token FROM accounts WHERE account_id=?',
                               (trial_account,)).fetchone()
        if not account or account[:2] != (tier, 'healthy'):
            return None
        if new_entry:
            from utils import promotion_pool
            if promotion_pool.purpose(conn, trial_account) != 'benefits':
                return None
            from utils.seed_lifecycle import _candidate_denial
            if _candidate_denial(conn, account[2], tier, seed, 0, 'shared', now, trial=True):
                return None
        # A session remains bound to its original execution account. Exhaustion
        # and purchase deny new turns at admission, not original task recovery.
        return {'user_id': uid, 'entitlement_id': 'trial', 'tier': tier,
                'account_id': trial_account, 'generation': 0}, pw_version, device_expiry
    owner = conn.execute('SELECT user_id,tier FROM user_entitlements WHERE entitlement_id=?', (eid,)).fetchone()
    if owner != (uid, tier):
        return None
    item = next((item for item in entitlement_store._project(
        conn, email, (uid, seed, status), now)['entitlements'] if item['entitlement_id'] == eid), None)
    seat = seat_store.get(conn, eid)
    if (item is None or item['status'] != 'active' or seat is None or seat.released
            or seat.account_id != item['account_id']):
        return None
    context: ChatContext = {
        'user_id': uid, 'entitlement_id': eid, 'tier': tier,
        'account_id': seat.account_id, 'generation': seat.generation,
    }
    return context, pw_version, device_expiry


def trial_entry_tier(sid: str, *, now: int | None = None) -> str | None:
    ts = int(time.time()) if now is None else now
    with _transaction() as conn:
        for host in configs.chat_hosts.values():
            live = _live_context(conn, sid, 'trial', host, ts, new_entry=True)
            if live:
                return live[0]['tier']
    return None


def _matches(saved, live):
    context, version, _ = live
    return (saved['user_id'] == context['user_id']
            and saved['account_id'] == context['account_id']
            and saved['generation'] == context['generation']
            and saved['pw_version'] == version)


def issue_exchange(sid: str, entitlement_id: str, target_host: str,
                   browser_nonce: str, *, now: int | None = None) -> str | None:
    """Issue a 60-second code after trusted website authentication/CSRF checks."""
    if not (_text(sid) and _text(entitlement_id) and _text(browser_nonce, minimum=32)):
        return None
    ts = int(time.time()) if now is None else now
    with _transaction(write=True) as conn:
        live = _live_context(conn, sid, entitlement_id, target_host, ts, new_entry=True)
        if live is None:
            return None
        context, version, device_expiry = live
        code = secrets.token_urlsafe(32)
        conn.execute('''INSERT INTO chat_exchanges
            (code_digest,sid,user_id,entitlement_id,account_id,generation,pw_version,
             host,created_at,expires_at,nonce_digest) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
            (_digest(code), sid, context['user_id'], entitlement_id,
             context['account_id'], context['generation'], version, target_host,
             ts, min(ts + EXCHANGE_SECONDS, device_expiry), _digest(browser_nonce)))
        return code


def consume_exchange(code: str, target_host: str, browser_nonce: str, *,
                     now: int | None = None) -> str | None:
    """Consume once across processes; the target cookie supplies browser_nonce."""
    if not (_text(code, minimum=32) and _text(browser_nonce, minimum=32)):
        return None
    ts = int(time.time()) if now is None else now
    with _transaction(write=True) as conn:
        conn.row_factory = sqlite3.Row
        saved = conn.execute('SELECT * FROM chat_exchanges WHERE code_digest=?', (_digest(code),)).fetchone()
        if saved is not None and saved['host'] == target_host:
            from utils import diagnostics
            diagnostics.bind(user_id=saved['user_id'], entitlement_id=saved['entitlement_id'],
                             account_id=saved['account_id'], identity_state='exchange_reference')
        if (saved is None or saved['host'] != target_host
                or not saved['created_at'] <= ts < saved['expires_at']
                or not hmac.compare_digest(saved['nonce_digest'], _digest(browser_nonce))):
            return None
        # Domain helpers use tuple rows. Keep the captured immutable row locally.
        conn.row_factory = None
        live = _live_context(conn, saved['sid'], saved['entitlement_id'], target_host, ts,
                             trial_account=saved['account_id'], new_entry=True)
        if live is None or not _matches(saved, live):
            return None
        context, version, device_expiry = live
        secret = secrets.token_urlsafe(32)
        conn.execute('''INSERT INTO chat_sessions
            (session_digest,sid,user_id,entitlement_id,account_id,generation,pw_version,
             host,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)''',
            (_digest(secret), saved['sid'], context['user_id'], context['entitlement_id'],
             context['account_id'], context['generation'], version, target_host, ts, device_expiry))
        conn.execute('DELETE FROM chat_exchanges WHERE code_digest=?', (_digest(code),))
        diagnostics.bind(identity_state='authorized', tier=context['tier'])
        diagnostics.event('entry_exchange_consumed')
        return secret


@timed("authorize")
def authorize_session(secret: str, host: str, *, now: int | None = None,
                      new_entry: bool = False) -> ChatContext | None:
    """Recheck every request/message; no cached authorization or fallback tier."""
    if not _text(secret, minimum=32):
        return None
    ts = int(time.time()) if now is None else now
    with _transaction() as conn:
        conn.row_factory = sqlite3.Row
        saved = conn.execute('SELECT * FROM chat_sessions WHERE session_digest=?', (_digest(secret),)).fetchone()
        if (saved is None or saved['host'] != host
                or not saved['created_at'] <= ts < saved['expires_at']):
            return None
        conn.row_factory = None
        live = _live_context(conn, saved['sid'], saved['entitlement_id'], host, ts,
                             trial_account=saved['account_id'],
                             new_entry=new_entry and saved['entitlement_id'] != 'free')
        return live[0] if live is not None and _matches(saved, live) else None


def authorize_repeat_entry(secret: str, host: str, entitlement_id: str,
                           sid_digest: str, *, now: int | None = None,
                           read_only: bool = False) -> ChatContext | None:
    """Reuse only a live cookie belonging to the verified website device.

    The HTTP caller verifies its short-lived, host/eid-bound signed proof first.
    New-entry checks are stricter than ongoing-task recovery (notably trials).
    """
    if not _text(secret, minimum=32) or not _text(sid_digest):
        return None
    ts = int(time.time()) if now is None else now
    with _transaction(write=entitlement_id == 'free' and not read_only) as conn:
        conn.row_factory = sqlite3.Row
        saved = conn.execute('SELECT * FROM chat_sessions WHERE session_digest=?', (_digest(secret),)).fetchone()
        if (saved is None or saved['host'] != host
                or saved['entitlement_id'] != entitlement_id
                or not saved['created_at'] <= ts < saved['expires_at']
                or not hmac.compare_digest(_digest(saved['sid']), sid_digest)):
            return None
        conn.row_factory = None
        live = _live_context(conn, saved['sid'], entitlement_id, host, ts,
                             trial_account=saved['account_id'],
                             new_entry=entitlement_id != 'free' or not read_only)
        return live[0] if live is not None and _matches(saved, live) else None


def issue_socket_reference(secret: str, host: str, upstream_url: str, *,
                           now: int | None = None) -> str | None:
    """Bind a trusted adapter's socket capability to one opaque Chat session.

    The adapter validates the configured upstream origin before calling. Browser
    input must never supply upstream_url. Only the random reference is public.
    """
    if not _text(secret, minimum=32) or not isinstance(upstream_url, str) or not upstream_url:
        return None
    ts = int(time.time()) if now is None else now
    if authorize_session(secret, host, now=ts) is None:
        return None
    with _transaction(write=True) as conn:
        expiry = conn.execute('SELECT expires_at FROM chat_sessions WHERE session_digest=? AND host=?',
                              (_digest(secret), host)).fetchone()
        if expiry is None:
            return None
        reference = secrets.token_urlsafe(32)
        conn.execute('DELETE FROM chat_socket_refs WHERE expires_at<=?', (ts,))
        conn.execute('INSERT INTO chat_socket_refs VALUES (?,?,?,?,?,?)',
                     (_digest(reference), _digest(secret), host, upstream_url,
                      ts, expiry[0]))
        return reference


def resolve_socket_reference(reference: str, secret: str, host: str, *,
                             now: int | None = None) -> str | None:
    """Resolve for the owning live session; open sockets also recheck it."""
    if not _text(reference, minimum=32) or not _text(secret, minimum=32):
        return None
    ts = int(time.time()) if now is None else now
    if authorize_session(secret, host, now=ts) is None:
        return None
    with _transaction() as conn:
        row = conn.execute('''SELECT upstream_url FROM chat_socket_refs
            WHERE reference_digest=? AND session_digest=? AND host=?
              AND created_at<=? AND expires_at>?''',
                           (_digest(reference), _digest(secret), host, ts, ts)).fetchone()
        return row[0] if row else None
