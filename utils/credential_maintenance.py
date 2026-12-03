"""Durable single-flight ST/RT renewal; SQLite commits precede cache publication."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import hashlib
import secrets
import time

from fastapi import HTTPException

from utils import globals, store

LEASE_SECONDS = 180
REFRESH_AHEAD_SECONDS = 300
MAX_ACCOUNTS_PER_TICK = 10
MAX_TICK_SECONDS = 60
CURSOR_KEY = 'credential_maintenance.cursor.v1'
BACKOFF_SECONDS = (30, 120, 600)
STOP_STATES = frozenset({'reauth_required', 'refresh_uncertain'})


class MaintenanceUnavailable(Exception):
    """Fixed text only: never include credential or upstream exception messages."""


@dataclass(frozen=True)
class Lease:
    account_id: str
    token: str
    version: int
    owner: str
    kind: str
    metadata: dict
    bundle: dict


@contextmanager
def _transaction():
    try:
        with store._WRITE_LOCK, closing(store._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
    except (ValueError, TypeError, store.sqlite3.Error) as exc:
        raise store.StoreError('Credential maintenance storage unavailable') from exc


def metadata(row):
    result = json.loads(row.get('refresh_info') or '{}')
    if not isinstance(result, dict) or not isinstance(result.get('credential_set', {}), dict):
        raise MaintenanceUnavailable('Invalid credential inventory')
    return result


def bundle_for(row, meta=None):
    meta = metadata(row) if meta is None else meta
    bundle = dict(meta.get('credential_set', {}))
    token = row['token']
    if token.startswith('sess-'):
        bundle.setdefault('session_token', token)
    elif row.get('token_type') == 'RefreshToken' or token.startswith(('rt-', 'rt_')) or len(token) == 45:
        bundle.setdefault('refresh_token', token)
    else:
        bundle.setdefault('access_token', token)
    if meta.get('token'):
        bundle.setdefault('access_token', meta['token'])
    return bundle


def expiry(bundle):
    from chatgpt.refreshToken import _decode_jwt_exp
    # A newer cache timestamp or guessed expires_at cannot extend the JWT.
    jwt = _decode_jwt_exp(bundle.get('access_token'))
    if jwt:
        return jwt
    value = bundle.get('expires_at', 0)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _channel(meta, kind, version, bundle=None):
    maintenance = meta.get('maintenance', {})
    if not isinstance(maintenance, dict):
        raise MaintenanceUnavailable('Invalid maintenance state')
    channels = maintenance.get('channels')
    entry = channels.get(kind, {}) if channels is not None else maintenance
    if bundle is not None and entry.get('source_fingerprint'):
        return entry if entry['source_fingerprint'] == _source_fingerprint(bundle, kind) else {}
    return entry if entry.get('credential_version') == version else {}


def _fingerprint(bundle):
    return hashlib.sha256(json.dumps(bundle, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _source_fingerprint(bundle, kind):
    field = {'st': 'session_token', 'rt': 'refresh_token', 'at': 'access_token'}[kind]
    return _fingerprint([bundle.get(field, ''), bundle.get('client_id', '') if kind == 'rt' else ''])


def _state(meta, kind, version, state, now, **fields):
    result = dict(meta)
    maintenance = dict(meta.get('maintenance', {}))
    channels = dict(maintenance.get('channels', {}))
    entry = dict(state=state, credential_version=version, checked_at=now, **fields)
    channels[kind] = entry
    result['maintenance'] = {**entry, 'kind': kind, 'channels': channels}
    return result


def _save_state(conn, account_id, meta, now):
    conn.execute('UPDATE accounts SET refresh_info=?,updated_at=? WHERE account_id=?',
                 (json.dumps(meta), now, account_id))


def acquire(token, kind, *, now=None):
    """Claim an account generation across processes; force never bypasses this."""
    now = int(time.time()) if now is None else now
    with _transaction() as conn:
        conn.row_factory = store.sqlite3.Row
        raw = conn.execute('SELECT * FROM accounts WHERE token=?', (token,)).fetchone()
        if raw is None:
            raise MaintenanceUnavailable('Account credential changed')
        row = dict(raw)
        if row.get('status') == 'disabled':
            raise MaintenanceUnavailable('Account disabled')
        meta, version = metadata(row), row['credential_version']
        bundle = bundle_for(row, meta)
        fingerprint = _fingerprint(bundle)
        state = _channel(meta, kind, version, bundle)
        if state.get('state') in STOP_STATES or state.get('next_retry_at', 0) > now:
            raise MaintenanceUnavailable('Credential maintenance deferred')
        prior = conn.execute('SELECT * FROM credential_leases WHERE account_id=?', (row['account_id'],)).fetchone()
        if prior and prior['source_fingerprint'] == _source_fingerprint(bundle, prior['kind']):
            if prior['expires_at'] > now:
                raise MaintenanceUnavailable('Credential maintenance already running')
            if prior['kind'] == 'rt' and prior['submitted']:
                updated = _state(meta, 'rt', version, 'refresh_uncertain', now, next_retry_at=0,
                                 reason='interrupted_submission', credential_fingerprint=fingerprint,
                                 source_fingerprint=_source_fingerprint(bundle, 'rt'))
                _save_state(conn, row['account_id'], updated, now)
                if not bundle_for(row, meta).get('session_token'):
                    conn.execute("UPDATE accounts SET status='unhealthy' WHERE account_id=? AND status!='disabled'",
                                 (row['account_id'],))
                conn.execute('DELETE FROM credential_leases WHERE account_id=?', (row['account_id'],))
                # Commit the uncertain marker before reporting deferred work.
                if kind == 'rt':
                    return None
                meta = updated
        owner = secrets.token_hex(16)
        conn.execute('INSERT OR REPLACE INTO credential_leases VALUES(?,?,?,?,?,?,?,0)',
                     (row['account_id'], owner, version, fingerprint, _source_fingerprint(bundle, kind),
                      kind, now + LEASE_SECONDS))
        return Lease(row['account_id'], token, version, owner, kind, meta, bundle_for(row, meta))


def submitted(lease, *, now=None):
    now = int(time.time()) if now is None else now
    with _transaction() as conn:
        _current(conn, lease)
        result = conn.execute('UPDATE credential_leases SET submitted=1 WHERE account_id=? AND owner=? '
                              'AND credential_version=? AND expires_at>? AND EXISTS('
                              'SELECT 1 FROM accounts WHERE account_id=? AND credential_version=?)',
                              (lease.account_id, lease.owner, lease.version, now,
                               lease.account_id, lease.version))
        if result.rowcount != 1:
            raise MaintenanceUnavailable('Credential generation changed before submission')


def _current(conn, lease):
    raw = conn.execute('SELECT refresh_info,token,credential_version FROM accounts WHERE account_id=?',
                       (lease.account_id,)).fetchone()
    lock = conn.execute('SELECT owner FROM credential_leases WHERE account_id=?', (lease.account_id,)).fetchone()
    if (not raw or raw[1] != lease.token or raw[2] != lease.version
            or not lock or lock[0] != lease.owner):
        raise MaintenanceUnavailable('Credential generation changed during renewal')
    meta = metadata({'refresh_info': raw[0]})
    if bundle_for({'token': raw[1]}, meta) != lease.bundle:
        raise MaintenanceUnavailable('Credential inventory changed during renewal')
    return meta


def fail(lease, state, reason, *, retry_after=0, now=None):
    now = int(time.time()) if now is None else now
    with _transaction() as conn:
        try:
            meta = _current(conn, lease)
        except MaintenanceUnavailable:
            current = conn.execute('SELECT refresh_info,token,credential_version FROM accounts WHERE account_id=?',
                                   (lease.account_id,)).fetchone()
            lock = conn.execute('SELECT submitted FROM credential_leases WHERE account_id=? AND owner=?',
                                (lease.account_id, lease.owner)).fetchone()
            if current and lock and lock[0] and lease.kind == 'rt':
                meta = metadata({'refresh_info': current[0]})
                bundle = bundle_for({'token': current[1]}, meta)
                if _source_fingerprint(bundle, 'rt') == _source_fingerprint(lease.bundle, 'rt'):
                    updated = _state(meta, 'rt', current[2], 'refresh_uncertain', now, next_retry_at=0,
                                     reason='changed_inventory_after_submission',
                                     source_fingerprint=_source_fingerprint(bundle, 'rt'))
                    _save_state(conn, lease.account_id, updated, now)
                    if not bundle.get('session_token'):
                        conn.execute("UPDATE accounts SET status='unhealthy' WHERE account_id=? AND status!='disabled'",
                                     (lease.account_id,))
            conn.execute('DELETE FROM credential_leases WHERE account_id=? AND owner=?',
                         (lease.account_id, lease.owner))
            return
        previous = _channel(meta, lease.kind, lease.version, lease.bundle)
        failures = int(previous.get('fail_count', 0)) + 1
        delay = max(BACKOFF_SECONDS[min(failures - 1, 2)], retry_after)
        updated = _state(meta, lease.kind, lease.version, state, now, fail_count=failures,
                         next_retry_at=now + delay if state == 'retry_wait' else 0, reason=reason,
                         credential_fingerprint=_fingerprint(lease.bundle),
                         source_fingerprint=_source_fingerprint(lease.bundle, lease.kind))
        updated.update(last_error=reason, last_error_at=now, fail_count=failures)
        _save_state(conn, lease.account_id, updated, now)
        if state in STOP_STATES and (lease.kind != 'rt' or not lease.bundle.get('session_token')):
            conn.execute("UPDATE accounts SET status='unhealthy' WHERE account_id=? AND status!='disabled'",
                         (lease.account_id,))
            from utils.pool_health_evidence import remember, reason as health_reason
            remember(conn, lease.account_id, [health_reason('maintenance_' + lease.kind, reason, now, lease.version)])
        conn.execute('DELETE FROM credential_leases WHERE account_id=? AND owner=?',
                     (lease.account_id, lease.owner))
    globals.refresh_map[lease.token] = updated


def publish(row, old_token):
    """Only publish committed state; cache migration never writes stale metadata."""
    new_token = row['token']
    globals.refresh_map.pop(old_token, None)
    globals.refresh_map[new_token] = metadata(row)
    if old_token == new_token:
        return
    globals.token_list[:] = [new_token if value == old_token else value for value in globals.token_list]
    from utils.antiban import circuit, cooldown
    for bucket in (globals.fp_map, globals.routing_config.get('bindings', {}),
                   globals.routing_config.get('account_meta', {}), globals.antiban_dead_tokens,
                   circuit._account_circuits, circuit._account_backoff_level, cooldown._account_next_available):
        if old_token in bucket:
            bucket[new_token] = bucket.pop(old_token)
    for name in ('account_index', 'account_preferred', 'account_since'):
        bucket = globals.antiban_bucket.get(name, {})
        if old_token in bucket:
            bucket[new_token] = bucket.pop(old_token)
    for bucket in globals.antiban_bucket.get('buckets', {}).values():
        bucket['accounts'] = [new_token if value == old_token else value for value in bucket.get('accounts', [])]
    globals.error_token_list[:] = [new_token if value == old_token else value for value in globals.error_token_list]
    for entry in globals.seed_map.values():
        if isinstance(entry, dict) and entry.get('token') == old_token:
            entry['token'] = new_token


def succeed(lease, patch, *, now=None):
    """Merge one trusted response and move its key/bindings in the same commit."""
    from utils import seed_lifecycle  # resolve cold dependencies outside write lock
    from utils.antiban.concurrency import anon_id
    from utils.pool_import import primary_credential
    now = int(time.time()) if now is None else now
    if not isinstance(patch.get('access_token'), str) or not patch['access_token']:
        raise MaintenanceUnavailable('No access credential in renewal')
    with _transaction() as conn:
        meta = _current(conn, lease)
        bundle = {**lease.bundle, **patch}
        new_token = primary_credential(bundle, lease.token)
        version = lease.version + 1
        # Refreshing one channel must not erase a separate channel's failure.
        for other, outcome in meta.get('maintenance', {}).get('channels', {}).items():
            field = 'session_token' if other == 'st' else 'refresh_token'
            if other != lease.kind and bundle.get(field) == lease.bundle.get(field):
                outcome['credential_version'] = version
                outcome['credential_fingerprint'] = _fingerprint(bundle)
        updated = _state(meta, lease.kind, version, 'credential_ready', now,
                         next_retry_at=0, fail_count=0, credential_fingerprint=_fingerprint(bundle),
                         source_fingerprint=_source_fingerprint(bundle, lease.kind))
        updated.update(credential_set=bundle, token=bundle['access_token'], timestamp=now,
                       jwt_exp=expiry(bundle), last_success_at=now, last_error='', last_error_at=0, fail_count=0)
        encoded = json.dumps(updated)
        if new_token != lease.token:
            if not store.rename_account(lease.token, new_token, connection=conn, refresh_info=encoded):
                raise MaintenanceUnavailable('Account rotation unavailable')
        else:
            conn.execute('UPDATE accounts SET refresh_info=?,credential_version=?,updated_at=? WHERE account_id=?',
                         (encoded, version, now, lease.account_id))
        conn.execute('DELETE FROM credential_leases WHERE account_id=? AND owner=?',
                     (lease.account_id, lease.owner))
    row = store.get_account_snapshot(account_id=lease.account_id)
    if row is None or row['credential_version'] != version:
        raise MaintenanceUnavailable('Credential changed before publication')
    publish(row, lease.token)
    return row


async def renew(token, kind, *, force=False):
    from chatgpt import refreshToken
    row = store.get_account_snapshot(token=token)
    if row is None:
        raise HTTPException(503, 'Account credential unavailable')
    bundle = bundle_for(row)
    now = int(time.time())
    state = _channel(metadata(row), kind, row['credential_version'], bundle)
    if state.get('state') in STOP_STATES:
        raise HTTPException(503, 'Account credential needs reauthentication')
    if not force and expiry(bundle) - now > REFRESH_AHEAD_SECONDS and bundle.get('access_token'):
        return bundle['access_token']
    lease = None
    try:
        lease = acquire(token, kind, now=now)
        if lease is None:
            raise MaintenanceUnavailable('Credential submission outcome uncertain')
        if kind == 'rt' and not lease.bundle.get('client_id'):
            fail(lease, 'reauth_required', 'oauth_client_unknown', now=now)
            raise MaintenanceUnavailable('Credential OAuth client unknown')
        patch = await refreshToken.request_credential_bundle(lease)
        result = succeed(lease, patch)
        return metadata(result)['credential_set']['access_token']
    except refreshToken.BundleFailure as exc:
        if lease:
            fail(lease, exc.state, exc.reason, retry_after=exc.retry_after)
        raise HTTPException(503, 'Account credential maintenance unavailable') from None
    except (MaintenanceUnavailable, store.StoreError):
        # If a response was returned but could not be persisted, an RT may have
        # rotated. Leave no optimistic cache result and do not submit it again.
        if lease:
            fail(lease, 'refresh_uncertain' if kind == 'rt' else 'retry_wait', 'commit_or_version_unavailable')
        raise HTTPException(503, 'Account credential maintenance unavailable') from None


def request_access_repair(token):
    """An upstream 401 schedules one bounded refresh for this credential version.

    The existing 60-second maintenance job owns the network operation and its
    durable lease/backoff. A generation request is never replayed here.
    """
    row = store.get_account_snapshot(token=token)
    if row is None or row.get('status') == 'disabled':
        return
    name = 'credential_repair.v1.' + row['account_id']
    version = str(row['credential_version'])
    previous = store.get_meta(name, strict=True)
    if previous != version:
        store.compare_and_set_meta(name, previous, version)


async def run_due_maintenance(now=None):
    """One bounded scheduler pass; ST wins when both channels are available."""
    now = int(time.time()) if now is None else now
    outcomes = {'checked': 0, 'renewed': 0, 'deferred': 0}
    started = time.monotonic()
    cursor = store.get_meta(CURSOR_KEY, strict=True) or ''
    last = cursor
    rows = sorted(store.list_accounts(), key=lambda row: (row['account_id'] <= cursor, row['account_id']))
    for row in rows:
        if outcomes['checked'] >= MAX_ACCOUNTS_PER_TICK or time.monotonic() - started >= MAX_TICK_SECONDS:
            break
        if row.get('status') == 'disabled':
            continue
        try:
            bundle = bundle_for(row)
            kind = 'st' if bundle.get('session_token') else 'rt' if bundle.get('refresh_token') else None
            if kind is None:
                if expiry(bundle) <= now:
                    outcomes['checked'] += 1
                    last = row['account_id']
                    lease = acquire(row['token'], 'at', now=now)
                    if lease:
                        fail(lease, 'reauth_required', 'access_expired_no_renewal', now=now)
                continue
            if kind == 'st' and bundle.get('refresh_token'):
                state = _channel(metadata(row), 'st', row['credential_version'], bundle)
                if state.get('state') in STOP_STATES:
                    kind = 'rt'  # Preserve credentials; this cannot restore website capability.
            ahead = REFRESH_AHEAD_SECONDS + int(hashlib.sha256(row['account_id'].encode()).hexdigest()[:4], 16) % 31
            repair = store.get_meta('credential_repair.v1.' + row['account_id'], strict=True) == str(row['credential_version'])
            if expiry(bundle) - now > ahead and not repair:
                continue
            state = _channel(metadata(row), kind, row['credential_version'], bundle)
            if state.get('state') in STOP_STATES or state.get('next_retry_at', 0) > now:
                continue
            outcomes['checked'] += 1
            last = row['account_id']
            await renew(row['token'], kind, force=True)
            outcomes['renewed'] += 1
        except (HTTPException, MaintenanceUnavailable, store.StoreError, ValueError):
            outcomes['deferred'] += 1
    if last != cursor:
        with _transaction() as conn:
            conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (CURSOR_KEY, last))
    return outcomes
