"""One-click public admin import, using the existing fenced browser worker."""
import json
import re
import secrets

from . import chrome_imports as imports
from . import clock
from . import slot_observability as snapshots

SLOTS = tuple(f'vm-plus-pool-{n}' for n in range(1, 5))


def _input_token(value):
    raw = str(value).strip()
    if len(raw) > 65536:
        raise ValueError('session_length')
    if raw.startswith('{'):
        def unique(pairs):
            result = {}
            for key, val in pairs:
                if key in result:
                    raise ValueError('session_format')
                result[key] = val
            return result
        try:
            doc = json.loads(raw, object_pairs_hook=unique)
        except (ValueError, RecursionError):
            raise ValueError('session_format') from None
        raw = doc.get('sessionToken')
        if not isinstance(raw, str):
            raise ValueError('session_format')
        raw = raw.strip()
    token = raw.removeprefix('sess-').replace('|||', '')
    if not token:
        raise ValueError('session_empty')
    if not 20 <= len(token) <= 65536:
        raise ValueError('session_length')
    if not re.fullmatch(r'[A-Za-z0-9_.~+/=-]+', token):
        raise ValueError('session_format')
    return token


def input_error(value):
    """Return fixed reasons only; never echo any credential or JSON field value."""
    try:
        _input_token(value)
    except ValueError as error:
        return str(error)
    return ''


def token_value(value):
    try:
        return _input_token(value)
    except ValueError:
        raise ValueError('session_invalid') from None


def slots_on(c, at):
    result = []
    for record in c.execute("SELECT slot_id FROM slot_snapshots ORDER BY slot_id").fetchall():
        sid=record[0]
        managed=c.execute("SELECT state FROM public_slots WHERE slot_id=?",(sid,)).fetchone()
        if managed and managed[0]!='ready': continue
        try:
            row = snapshots.get_on(c, sid, at)
        except ValueError:
            continue
        row['account_count'] = c.execute('SELECT COUNT(*) FROM accounts WHERE slot_id=?', (sid,)).fetchone()[0]
        row['pending_count'] = c.execute("SELECT COUNT(*) FROM chrome_imports WHERE slot_id=? AND state NOT IN ('committed','cancelled','expired','failed') AND expires_at>?", (sid, at)).fetchone()[0]
        result.append(row)
    return result


def _running_task_on(c, account_id):
    return c.execute(
        "SELECT 1 FROM pb_tasks t JOIN pb_leases l USING(lease_id)"
        " WHERE l.account_id=? AND t.state='running' LIMIT 1", (account_id,)).fetchone() is not None


def _movable_on(c, account_id, slot_id, at, *, import_id=''):
    from . import pool_store
    target = c.execute('SELECT * FROM accounts WHERE account_id=?', (account_id,)).fetchone()
    slot = c.execute('SELECT * FROM public_slots WHERE slot_id=?', (slot_id,)).fetchone()
    if (not target or target['status'] != 'active' or not target['upstream_email']
            or target['slot_id'] == slot_id or not target['slot_id']
            or not slot or slot['source'] != 'managed' or slot['proxy_trusted']
            or slot['state'] != 'ready' or target['tier'] not in json.loads(slot['tiers'])):
        raise ValueError('move_slot_not_ready')
    # A move retains account and task identity. An unreleased recovery row for
    # a terminal task is not executing work; do not rewrite it to permit a move.
    if _running_task_on(c, account_id) or pool_store.public_occupied_on(c, account_id, at):
        raise ValueError('account_busy')
    occupying = c.execute("SELECT COUNT(*) FROM accounts WHERE slot_id=? AND status<>'off'", (slot_id,)).fetchone()[0]
    pending = c.execute(
        "SELECT COUNT(*) FROM chrome_imports WHERE slot_id=? AND id<>? AND expires_at>?"
        " AND state NOT IN ('committed','cancelled','expired','failed')",
        (slot_id, import_id, at)).fetchone()[0]
    if occupying + pending >= (1 if slot['exclusive'] else 3):
        raise ValueError('move_slot_full')
    return target


def _move_token_on(c, row, at):
    from . import serviceability
    target = _movable_on(c, row['account_id'], row['slot_id'], at, import_id=row['id'])
    source = c.execute(serviceability.SELECT+' WHERE a.account_id=?', (row['account_id'],)).fetchone()
    cred = c.execute('SELECT * FROM account_credentials WHERE account_id=? ORDER BY version DESC LIMIT 1',
                     (row['account_id'],)).fetchone()
    if (not cred or cred['version'] != row['credential_version']
            or cred['binding_revision'] != target['binding_revision']
            or not serviceability.has_auth_material(source)):
        raise ValueError('move_session_unavailable')
    jar = json.loads(cred['jar'] or '{}')
    key = '__Secure-next-auth.session-token'
    parts = [jar[f'{key}.{i}'] for i in range(sum(name.startswith(key+'.') for name in jar))]
    return token_value(cred['session_token'] or jar.get(key) or ''.join(parts))


def require_idle_change_on(c, account_id, at, import_id=''):
    from . import commerce, public_pool_policy
    if (not public_pool_policy.active_on(c)
            or account_id in public_pool_policy.sites_on(c)
            or commerce.occupied_on(c, account_id, at)
            or commerce.tasks_pending_on(c, account_id)
            or _running_task_on(c, account_id)
            or c.execute("SELECT 1 FROM chrome_imports WHERE account_id=? AND id<>?"
                         " AND expires_at>? AND state NOT IN ('committed','failed','cancelled','expired')",
                         (account_id, import_id, at)).fetchone()):
        raise ValueError('skill_account_not_idle')


def require_archived_empty_on(c, account_id):
    if (not c.execute("SELECT 1 FROM pool_archive WHERE resource='accounts' AND target=?",(account_id,)).fetchone()
        or any(c.execute(f"SELECT 1 FROM {table} WHERE account_id=? LIMIT 1",(account_id,)).fetchone()
               for table in ('pb_leases','pb_owners','pb_content','pool_leases','commerce_reservations','account_serving_sites'))):
        raise ValueError('archived_account_has_history')


def create_on(c, admin_id, sid, token, request_key, at, account_id='', slot_id='', tier='plus', *, repair=False, move=False, idle_only=False, staged=False):
    if staged and (repair or move or not slot_id or tier != 'plus'):
        raise ValueError('invalid_staged_import')
    if move:
        if token or repair or not account_id or not slot_id:
            raise ValueError('move_invalid')
    else:
        token = token_value(token)
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,100}', request_key):
        raise ValueError('request_invalid')
    old = c.execute('SELECT import_id FROM public_st_requests WHERE admin_id=? AND request_key=?', (admin_id, request_key)).fetchone()
    if old:
        return imports.public(imports.get_on(c, old[0], admin_id, sid, at))
    if idle_only:
        require_idle_change_on(c, account_id, at)
    imports.expire_on(c, at)
    slots = [s for s in slots_on(c, at) if s['available'] and tier in s['tiers'] and (not slot_id or s['slot_id']==slot_id)]
    target = None
    if repair and not account_id:
        raise ValueError('repair_binding_changed')
    if account_id:
        target = c.execute('SELECT * FROM accounts WHERE account_id=?', (account_id,)).fetchone()
        if staged:
            require_archived_empty_on(c, account_id)
        if move:
            target = _movable_on(c, account_id, slot_id, at)
            if tier != target['tier']:
                raise ValueError('tier_invalid')
        elif repair:
            if (not target or not target['slot_id'] or not target['egress_id']
                    or tier != target['tier'] or (slot_id and slot_id != target['slot_id'])):
                raise ValueError('repair_binding_changed')
        elif not target or target['status'] not in ('paused','off'):
            raise ValueError('account_must_be_paused')
        if not repair and not move and _running_task_on(c, account_id):
            raise ValueError('account_busy')
        if not slot_id and target['slot_id']: slots = [s for s in slots if s['slot_id'] == target['slot_id']]
    if not slots:
        raise ValueError('slot_unavailable')
    slot = min(slots, key=lambda s: (s['account_count'] + s['pending_count'], s['slot_id']))
    if repair and (target['egress_id'] != slot['egress_id'] or target['client_egress_id'] != slot['egress_id']):
        raise ValueError('repair_binding_changed')
    policy=c.execute('SELECT * FROM public_slots WHERE slot_id=?',(slot['slot_id'],)).fetchone()
    count=slot['account_count']-int(bool(target and target['slot_id']==slot['slot_id']))
    if policy and policy['exclusive'] and count+slot['pending_count']>=1:raise ValueError('exclusive_in_use')
    # Always a new isolated profile, including explicit paused-account refresh:
    # a bad token must never overwrite an existing saved browser identity.
    profile = 'pb-' + secrets.token_hex(12)
    c.execute('INSERT INTO public_chrome_profiles VALUES (?,?,?)', (slot['slot_id'], profile, at))
    members = [*slot['pool_members'], {'id': profile, 'concurrency': 1, 'weight': 1}]
    c.execute('UPDATE slot_snapshots SET pool_members=? WHERE slot_id=?', (json.dumps(sorted(members, key=lambda m: m['id'])), slot['slot_id']))
    row = imports.create_on(c, admin_id, sid, account_id, tier, slot['slot_id'], True, at, profile)
    payload = {'move': True} if move else {('repair_session_token' if repair else 'session_token'): token, 'repair': bool(repair)}
    if idle_only:
        payload['idle_only'] = True
    if staged:
        payload['staged'] = True
    if move:
        _move_token_on(c, imports.get_on(c, row['id'], admin_id, sid, at), at)
    c.execute("UPDATE chrome_imports SET state='opening',bundle_json=? WHERE id=?", (json.dumps(payload), row['id']))
    c.execute('INSERT INTO public_st_requests VALUES (?,?,?)', (admin_id, request_key, row['id']))
    snapshots.enqueue_on(c, 'chrome.staged' if staged else 'chrome.st', row['id'], admin_id, at)
    return imports.public(imports.get_on(c, row['id'], admin_id, sid, at))


async def execute(db, config, job, ref):
    from mirror.import_validation import validate

    from . import chrome_transport, linux_chrome
    def current(c):
        snapshots.guard_on(c, job)
        row = c.execute('SELECT * FROM chrome_imports WHERE id=?', (ref,)).fetchone()
        if not row or row['expires_at'] <= clock.now() or row['state'] in ('cancelled', 'expired', 'failed'):
            raise ValueError('import_expired')
        return dict(row)
    row = db.read_now(current)
    if row['state'] == 'committed':
        return
    slot = db.read_now(lambda c: imports.require_slot_on(c, row['slot_id'], row['tier'], clock.now()))
    db.read_now(lambda c: imports.require_preview_on(c, row))
    if slot['revision'] != row['slot_revision']:
        raise ValueError('slot_changed')
    route = chrome_transport.route(row['slot_id'], config.get('chrome_config'))
    chrome_transport.require_slot_route(route, slot)
    proxy = db.read_now(lambda c: c.execute('SELECT url FROM egress WHERE egress_id=?', (slot['egress_id'],)).fetchone()[0])
    payload = json.loads(row['bundle_json'])
    if (payload.get('staged') is True) != (job['kind'] == 'chrome.staged'):
        raise ValueError('staged_job_mismatch')
    repair = payload.get('repair') is True
    move = payload.get('move') is True
    if payload.get('idle_only') is True:
        db.read_now(lambda c: require_idle_change_on(c, row['account_id'], clock.now(), ref))
    token = (db.read_now(lambda c: _move_token_on(c, row, clock.now())) if move
             else token_value(payload['repair_session_token' if repair else 'session_token']))
    bundle = await chrome_transport.request(route, 'POST', '/profiles/' + row['profile_id'] + '/import-session', {
        'slot_id': row['slot_id'], 'timezone': slot['proxy_timezone'], 'proxy_id': slot['proxy_id'],
        'proxy_url': proxy, 'session_token': token, 'request_id': ref,
    })
    db.read_now(current)
    if bundle.get('exit_ip') != slot['exit_ip']:
        raise ValueError('exit_ip_mismatch')
    profile, jar = linux_chrome.capture_profile(linux_chrome.manual_bundle(bundle), slot['proxy_timezone'])
    expected = db.read_now(lambda c: c.execute('SELECT upstream_email FROM accounts WHERE account_id=?', (row['account_id'],)).fetchone())
    proof = await validate(bundle, profile, jar, proxy, row['account_id'], row['tier'], slot['exit_ip'],
                           allow_free=True, **({'expected_email': expected[0]} if expected and expected[0] else {}))
    proof.update(validated_at=clock.now(), chrome_base=route['base_url'])
    def commit(c):
        current(c)
        if payload.get('idle_only') is True:
            require_idle_change_on(c, row['account_id'], clock.now(), ref)
        if move:
            old = _movable_on(c, row['account_id'], row['slot_id'], clock.now(), import_id=ref)
            if proof['identity']['plan'] != row['tier']:
                raise ValueError('plan_mismatch')
            egress = c.execute('SELECT url,state FROM egress WHERE egress_id=?', (slot['egress_id'],)).fetchone()
            if not egress or egress['url'] != proxy or egress['state'] != 'active':
                raise ValueError('slot_changed')
        elif repair:
            target = c.execute('SELECT * FROM accounts WHERE account_id=?', (row['account_id'],)).fetchone()
            if (not target or target['slot_id'] != row['slot_id'] or target['tier'] != row['tier']
                    or target['egress_id'] != slot['egress_id'] or target['client_egress_id'] != slot['egress_id']):
                raise ValueError('repair_binding_changed')
            egress = c.execute('SELECT url,state FROM egress WHERE egress_id=?', (slot['egress_id'],)).fetchone()
            if not egress or egress['url'] != proxy or egress['state'] != 'active':
                raise ValueError('repair_binding_changed')
            if proof['identity']['plan'] != row['tier']:
                raise ValueError('plan_mismatch')
        elif row['account_id'] and _running_task_on(c, row['account_id']):
            raise ValueError('account_busy')
        if payload.get('staged') is True and row['account_id']:
            require_archived_empty_on(c, row['account_id'])
        policy=c.execute('SELECT * FROM public_slots WHERE slot_id=?',(row['slot_id'],)).fetchone()
        if policy:
            if policy['state']!='ready' or row['tier'] not in json.loads(policy['tiers']):raise ValueError('slot_changed')
            if policy['exclusive'] and c.execute('SELECT 1 FROM accounts WHERE slot_id=? AND account_id<>?',(row['slot_id'],row['account_id'])).fetchone():raise ValueError('exclusive_in_use')
        c.execute("UPDATE chrome_imports SET state='verified',bundle_json='',verified_json=?,summary_json=? WHERE id=?",
                  (json.dumps(proof), json.dumps(proof['identity']), ref))
        fresh = dict(c.execute('SELECT * FROM chrome_imports WHERE id=?', (ref,)).fetchone())
        aid = imports.commit_verified_on(c, fresh, True, clock.now())
        if payload.get('staged') is True:
            c.execute("UPDATE accounts SET purpose='off',status='active' WHERE account_id=?", (aid,))
            if row['account_id']:
                c.execute("DELETE FROM pool_archive WHERE resource='accounts' AND target=?", (aid,))
        if repair:
            from . import audit
            audit.record_on(c, row['admin_id'], 'account.credentials_repaired', aid,
                            'same identity, tier and proxy; tasks and ownership retained', clock.now())
        if move:
            from . import audit
            audit.record_on(c, row['admin_id'], 'account.slot_moved', aid,
                            old['slot_id']+' -> '+row['slot_id'], clock.now())
        # Preserve the operator's active/paused/off state; never release tasks here.
        snapshots.finish_on(c, job, clock.now())
        return aid
    db.write_now(commit)
