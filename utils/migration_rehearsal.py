"""Offline-only SQLite migration rehearsal and guarded candidate restoration.

No network, production mutation or global store-path override. Candidate
migration executes the existing migration code in a short-lived subprocess.
Restoration holds a SQLite writer transaction while checking *all* stored facts,
including credentials; its report exposes only the resulting digest.
"""
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import time

from utils import store

MANIFEST = '.rehearsal.json'


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _uri(path, mode='ro'):
    return Path(path).resolve().as_uri() + '?mode=' + mode


def _plain_path(path):
    path = Path(path).absolute()
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('Symlink paths are not offline candidates')
    return path.resolve()


def _identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('Unsafe database file')
    return [info.st_dev, info.st_ino]


def _private_json(path, data):
    temporary = path.with_name(path.name + '.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _operation(directory):
    path = directory / '.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise store.StoreError('Offline candidate busy') from None
        yield
    finally:
        os.close(fd)


def _fingerprint(conn, schema='main'):
    digest = hashlib.sha256()
    def feed(value):
        encoded = json.dumps(value, ensure_ascii=True, separators=(',', ':'),
            default=lambda value: {'blob': base64.b64encode(value).decode()}).encode()
        digest.update(len(encoded).to_bytes(8, 'big'))
        digest.update(encoded)
    for setting in ('user_version', 'application_id'):
        feed([setting, conn.execute(f'PRAGMA {schema}.{setting}').fetchone()[0]])
    objects = conn.execute(f'SELECT type,name,tbl_name,sql FROM {schema}.sqlite_schema '
                           'ORDER BY type,name').fetchall()
    for row in objects:
        feed(tuple(row))
    for kind, name, _, _ in objects:
        if kind != 'table':
            continue
        # Canonical typed values make fingerprints independent of WAL layout,
        # vacuuming and physical page placement. Every column is included.
        columns = [row[1] for row in conn.execute(f'PRAGMA {schema}.table_info({_quote(name)})')]
        order = ','.join(_quote(column) for column in columns)
        for row in conn.execute(f'SELECT * FROM {schema}.{_quote(name)}' + (' ORDER BY '+order if order else '')):
            feed([name, tuple(row)])
    return digest.hexdigest()


def fingerprint(path):
    try:
        with closing(sqlite3.connect(_uri(path), uri=True, timeout=1)) as conn:
            conn.execute('BEGIN')
            return _fingerprint(conn)
    except sqlite3.Error:
        raise store.StoreError('Cannot fingerprint database') from None


def _registered(candidate):
    path = _plain_path(candidate)
    manifest = path.parent / MANIFEST
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError('Target is not a registered offline candidate')
    data = json.loads(manifest.read_text())
    if str(path) != data.get('candidate_path') or path == Path(data['source_path']):
        raise ValueError('Target is not a registered offline candidate')
    if _identity(path) != data['candidate_identity']:
        raise ValueError('Candidate identity changed')
    snapshot = _plain_path(data['snapshot_path'])
    if snapshot.parent != path.parent or _identity(snapshot) != data['snapshot_identity']:
        raise ValueError('Snapshot identity changed')
    return path, snapshot, data


def _backup(source, destination):
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    deadline = time.monotonic() + 10
    def progress(*_):
        if time.monotonic() > deadline:
            raise store.StoreError('Snapshot timeout')
    with closing(sqlite3.connect(_uri(source), uri=True, timeout=1)) as original:
        with closing(sqlite3.connect(destination, timeout=1)) as target:
            original.backup(target, pages=128, progress=progress, sleep=0.01)
            if target.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                raise store.StoreError('Snapshot integrity check failed')


def _migrate_worker(candidate, now):
    """Called only in the isolated CLI child, never against its inherited DB."""
    from utils import entitlement_store
    store._DB_PATH, store._INITIALIZED = candidate, False
    store.time.time = lambda: now
    store.init_db()
    if not store._INITIALIZED:
        raise store.StoreError('Candidate migration failed')
    with closing(store._connect()) as conn:
        emails = [row[0] for row in conn.execute('SELECT email FROM user_auth ORDER BY email')]
    codes = set()
    for email in emails:
        result = entitlement_store.sync_user_entitlements(email, now=now)
        codes.update(item['code'] for item in result['conflicts'])
    print('REHEARSAL_RESULT=' + json.dumps(sorted(codes)))


def migrate_copy(candidate, *, now=None):
    path, snapshot, registered = _registered(candidate)
    stamp = int(time.time()) if now is None else int(now)
    with _operation(path.parent):
        if fingerprint(path) != registered['candidate_fingerprint']:
            raise ValueError('Candidate has new writes; forward fix required')
        env = {**os.environ, 'PYTHON_DOTENV_DISABLED': '1', 'FLEET_DB_PATH': str(path),
               'PYTHONPATH': str(Path(__file__).resolve().parents[1]),
               'ENABLE_GATEWAY': 'false', 'SCHEDULED_REFRESH': 'false'}
        from utils import configs
        env['MAX_SHARED_SEEDS_PER_ACCOUNT'] = str(configs.max_shared_seeds_per_account)
        try:
            result = subprocess.run([sys.executable, '-c',
                'from utils.migration_rehearsal import _migrate_worker; import sys; '
                '_migrate_worker(sys.argv[1],int(sys.argv[2]))', str(path), str(stamp)],
                cwd=path.parent, env=env, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            raise store.StoreError('Candidate migration timed out') from None
        lines = [line for line in result.stdout.splitlines() if line.startswith('REHEARSAL_RESULT=')]
        if result.returncode or not lines:
            # Child diagnostics could contain legacy field values. Do not relay.
            raise store.StoreError('Candidate migration failed')
        os.chmod(path, 0o600)
        registered['candidate_fingerprint'] = fingerprint(path)
        _private_json(path.parent / MANIFEST, registered)
        return {'status': 'migrated', 'conflicts': [{'code': code} for code in json.loads(lines[-1].split('=',1)[1])]}


def _rows(conn, table):
    return [dict(row) for row in conn.execute('SELECT * FROM ' + _quote(table))]


def _inventory(path, now):
    """Read old and new schemas without invoking mutating catalog helpers."""
    with closing(sqlite3.connect(_uri(path), uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        users, bindings, accounts, orders = [_rows(conn, table) for table in ('user_auth','users','accounts','orders')]
        trials, reservations, conversations, usage, meta = [_rows(conn, table) for table in
            ('trial_grants','trial_reservations','conversations','usage_events','meta')]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        catalog = {row['plan_id']: row for row in _rows(conn, 'plan_catalog')} if 'plan_catalog' in tables else {}
        entitlements = _rows(conn, 'user_entitlements') if 'user_entitlements' in tables else []
        seats = _rows(conn, 'entitlement_seats') if 'entitlement_seats' in tables else []
    from utils.plans import DURATION_DAYS
    from utils.seed_lifecycle import retention_days
    owners, codes, terms, money = {}, set(), {}, {}
    for row in users:
        owners.setdefault(row['seed'], []).append(row['email'])
    if any(len(emails) != 1 for emails in owners.values()):
        codes.add('ambiguous_seed_owner')
    emails = {row['email'] for row in users}
    for order in orders:
        if order['email'] not in emails:
            codes.add('orphan_order')
        if order['status'] != 'paid':
            continue
        currency = order.get('currency') or 'UNKNOWN'
        try:
            amount = Decimal(str(order['amount'])) * 100
            if not amount.is_finite() or amount != amount.to_integral_value() or amount < 0:
                raise ValueError
            money[currency] = money.get(currency, 0) + int(amount)
        except (InvalidOperation, ValueError):
            codes.add('invalid_paid_amount')
        if currency == 'UNKNOWN':
            codes.add('unknown_currency')
        plan = order.get('tier_id') or ''
        detail = catalog.get(plan, {})
        pieces = plan.split('-')
        tier = order.get('snapshot_tier') or detail.get('tier') or (pieces[0] if pieces[0] in ('plus','pro') else '')
        density = order.get('snapshot_density') or detail.get('density') or (pieces[1] if len(pieces)==3 and pieces[1] in ('solo','shared') else 'shared')
        days = ((order.get('duration_seconds') or 0) // 86400 or detail.get('days')
                or (DURATION_DAYS.get(pieces[2]) if len(pieces)==3 else 30 if plan in ('plus','pro') else None))
        if not tier or not days:
            codes.add('unknown_paid_plan')
            continue
        start = order.get('service_start_at') or order.get('created_at') or 0
        expiry = order.get('expires_at') or start + days * 86400
        terms[order['order_id']] = (tier, density, days, start, expiry)
    by_owner_tier = {}
    for order in orders:
        if order['order_id'] in terms:
            tier,density,days,start,expiry = terms[order['order_id']]
            if expiry + retention_days(max(0,(expiry-start)//86400))*86400 > now:
                by_owner_tier.setdefault((order['email'],tier), set()).add((density,order.get('snapshot_seat_count')))
    if any(len(values)>1 for values in by_owner_tier.values()):
        codes.add('mixed_vehicle_terms')
    account_map = {row['token']: row for row in accounts}
    occupancy = {}
    for binding in bindings:
        if not binding.get('current_account'):
            continue
        account = account_map.get(binding['current_account'])
        if not account:
            codes.add('binding_account_missing')
            continue
        if binding.get('plan_type') != account.get('plan_type'):
            codes.add('binding_tier_mismatch')
        matched = [terms[o['order_id']] for o in orders if o['email'] in owners.get(binding['seed'], [])
                   and o['order_id'] in terms and terms[o['order_id']][0] == account['plan_type']]
        if not matched:
            continue
        tier,density,days,start,expiry = max(matched, key=lambda row: row[4])
        if expiry > now:
            occupancy[(owners[binding['seed']][0],tier)] = 'active'
        elif expiry + retention_days(max(0,(expiry-start)//86400))*86400 > now:
            occupancy[(owners[binding['seed']][0],tier)] = 'retained'
    users_by_id = {row.get('user_id'): row['email'] for row in users if row.get('user_id')}
    by_entitlement = {row['entitlement_id']: row for row in entitlements}
    formal_owners = {}
    for eid, entitlement in by_entitlement.items():
        email = users_by_id.get(entitlement['user_id'])
        if email:
            owner = 'chat:' + hashlib.sha256((entitlement['user_id']+':'+eid).encode()).hexdigest()
            formal_owners[owner] = email
    for seat in seats:
        if seat['released']:
            continue
        entitlement = by_entitlement.get(seat['entitlement_id'], {})
        email = users_by_id.get(entitlement.get('user_id'))
        term = terms.get(seat['source_order_id'])
        if not email or not term:
            codes.add('seat_source_missing')
            continue
        tier,density,days,start,expiry = term
        if expiry > now:
            occupancy[(email,tier)] = 'active'
        elif expiry + retention_days(max(0,(expiry-start)//86400))*86400 > now:
            occupancy[(email,tier)] = 'retained'
    account_ids = set(account_map) | {row['account_id'] for row in accounts if row.get('account_id')}
    known = sum((len(owners.get(row['seed'], [])) == 1 or row['seed'] in formal_owners)
                and row['account'] in account_ids for row in conversations)
    result = {'users': len(users), 'paid_minor_by_currency': money,
        'accounts_by_tier': {tier: sum(row['plan_type']==tier for row in accounts) for tier in ('plus','pro')},
        'order_expiries': {row['order_id']: row['expires_at'] for row in orders},
        'trial': {'total': sum(row['total'] for row in trials), 'used': sum(row['used'] for row in trials),
                  'reserved': sum(row['status']=='reserved' for row in reservations)},
        'capacity': {'active': sum(value=='active' for value in occupancy.values()),
                     'retained': sum(value=='retained' for value in occupancy.values()),
                     'holds': sum(row['key'].startswith('checkout.capacity.v1:') for row in meta)},
        'ownership': {'known_conversations': known, 'unresolved_conversations': len(conversations)-known,
                      'usage_events': len(usage)}}
    return result, codes


def _legacy_preserved(snapshot, candidate):
    """All original columns and rows survive; new migration columns are allowed."""
    with closing(sqlite3.connect(_uri(snapshot), uri=True)) as old, closing(sqlite3.connect(_uri(candidate), uri=True)) as new:
        for table, in old.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            columns = [row[1] for row in old.execute('PRAGMA table_info('+_quote(table)+')')]
            names = ','.join(_quote(column) for column in columns)
            sql = 'SELECT '+names+' FROM '+_quote(table)+' ORDER BY '+names
            original, migrated = old.execute(sql).fetchall(), new.execute(sql).fetchall()
            if table == 'meta':
                if any(row not in migrated for row in original):
                    return False
            elif original != migrated:
                return False
    return True


def rehearse(source, output_dir, *, now=None):
    source, directory = _plain_path(source), _plain_path(output_dir)
    stamp = int(time.time()) if now is None else int(now)
    if directory == source.parent or source == directory:
        raise ValueError('Rehearsal needs a separate private directory')
    if not directory.exists():
        directory.mkdir(mode=0o700, parents=True)
    if stat.S_IMODE(directory.stat().st_mode) != 0o700:
        raise ValueError('Rehearsal directory must have mode 0700')
    with _operation(directory):
        manifest = directory / MANIFEST
        if manifest.exists():
            old = json.loads(manifest.read_text())
            candidate, snapshot, registration = _registered(old['candidate_path'])
            if source != Path(registration['source_path']) or fingerprint(source) != registration['snapshot_fingerprint']:
                raise ValueError('Source changed; use a new rehearsal directory')
            if fingerprint(candidate) != registration['candidate_fingerprint']:
                raise ValueError('Candidate has new writes; forward fix required')
        else:
            if any(p.name != '.lock' for p in directory.iterdir()):
                raise ValueError('Rehearsal directory is not empty')
            snapshot, candidate = directory/'snapshot.sqlite', directory/'candidate.sqlite'
            fd = os.open(directory/'version.txt', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as version:
                version.write((Path(__file__).resolve().parents[1]/'version.txt').read_text())
            _backup(source, snapshot)
            _backup(snapshot, candidate)
            registration = {'source_path': str(source), 'snapshot_path': str(snapshot), 'candidate_path': str(candidate),
                'snapshot_identity': _identity(snapshot), 'candidate_identity': _identity(candidate),
                'snapshot_fingerprint': fingerprint(snapshot), 'candidate_fingerprint': fingerprint(candidate)}
            _private_json(manifest, registration)
    before, codes = _inventory(snapshot, stamp)
    first = migrate_copy(candidate, now=stamp)
    after, after_codes = _inventory(candidate, stamp)
    once = fingerprint(candidate)
    second = migrate_copy(candidate, now=stamp)
    idempotent = fingerprint(candidate) == once
    codes.update(after_codes)
    codes.update(row['code'] for result in (first,second) for row in result['conflicts'])
    if before != after:
        codes.add('reconciliation_mismatch')
    if not _legacy_preserved(snapshot, candidate):
        codes.add('legacy_data_changed')
    if not idempotent:
        codes.add('non_idempotent_migration')
    report = {'status': 'conflict' if codes else 'ready', 'conflicts': [{'code': code} for code in sorted(codes)],
        'idempotent': idempotent, 'before': before, 'after': after,
        'snapshot_path': str(snapshot), 'candidate_path': str(candidate),
        'snapshot_fingerprint': registration['snapshot_fingerprint'], 'candidate_fingerprint': fingerprint(candidate)}
    _private_json(directory/'report.json', report)
    return report


def restore_snapshot(snapshot, target, *, expected_fingerprint):
    path, registered_snapshot, registration = _registered(target)
    if _plain_path(snapshot) != registered_snapshot:
        raise ValueError('Snapshot is not registered for this candidate')
    if expected_fingerprint != registration['candidate_fingerprint']:
        return {'status': 'new_writes'}
    with _operation(path.parent):
        try:
            with closing(sqlite3.connect(_uri(path,'rw'), uri=True, timeout=0.2, isolation_level=None)) as conn:
                conn.execute('PRAGMA foreign_keys=OFF')
                conn.execute('ATTACH DATABASE ? AS original', (_uri(registered_snapshot),))
                conn.execute('BEGIN EXCLUSIVE')
                try:
                    if _fingerprint(conn) != expected_fingerprint:
                        conn.execute('ROLLBACK')
                        return {'status': 'new_writes'}
                    if _fingerprint(conn,'original') != registration['snapshot_fingerprint']:
                        raise ValueError('Snapshot content changed')
                    objects = conn.execute("SELECT type,name,sql FROM original.sqlite_schema WHERE sql IS NOT NULL ORDER BY name").fetchall()
                    # Triggers are installed only after data so their side effects
                    # cannot issue fresh identities or rewrite restored values.
                    for kind in ('view','trigger','index','table'):
                        for name, in conn.execute("SELECT name FROM main.sqlite_schema WHERE type=? AND name NOT LIKE 'sqlite_%'", (kind,)).fetchall():
                            conn.execute('DROP '+kind.upper()+' '+_quote(name))
                    for kind,name,sql in objects:
                        if kind == 'table' and not name.startswith('sqlite_'):
                            conn.execute(sql)
                            columns = [row[1] for row in conn.execute('PRAGMA original.table_xinfo('+_quote(name)+')') if row[6]==0]
                            names = ','.join(_quote(column) for column in columns)
                            conn.execute('INSERT INTO main.'+_quote(name)+' ('+names+') SELECT '+names+' FROM original.'+_quote(name))
                    if any(name=='sqlite_sequence' for _,name,_ in objects):
                        conn.execute('DELETE FROM main.sqlite_sequence')
                        conn.execute('INSERT INTO main.sqlite_sequence SELECT * FROM original.sqlite_sequence')
                    for kind,name,sql in objects:
                        if kind in ('index','view','trigger'):
                            conn.execute(sql)
                    for setting in ('user_version','application_id'):
                        value = conn.execute('PRAGMA original.'+setting).fetchone()[0]
                        conn.execute('PRAGMA main.'+setting+'='+str(value))
                    if conn.execute('PRAGMA main.integrity_check').fetchone() != ('ok',):
                        raise store.StoreError('Restored candidate integrity failed')
                    if _fingerprint(conn) != registration['snapshot_fingerprint']:
                        raise store.StoreError('Restored candidate differs from snapshot')
                    conn.execute('COMMIT')
                except BaseException:
                    if conn.in_transaction:
                        conn.execute('ROLLBACK')
                    raise
        except sqlite3.OperationalError as exc:
            if 'locked' in str(exc) or 'busy' in str(exc):
                return {'status': 'busy'}
            raise store.StoreError('Offline restoration failed') from None
        registration['candidate_fingerprint'] = fingerprint(path)
        _private_json(path.parent/MANIFEST, registration)
        return {'status': 'restored'}
