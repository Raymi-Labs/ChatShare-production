"""Operator inventory projected from the same live claims as allocation.

No credentials leave this module. Historical credential rows stay intact; their
stable identities, claims and operator controls are grouped for presentation.
"""
from collections import defaultdict
from contextlib import closing
import json
import hashlib
import time

from utils import catalog_store, seat_store, seed_lifecycle, store, pool_health_evidence, promotion_pool
from utils.antiban.concurrency import anon_id

CONTROL_KEY = 'pool.controls.v1'
DIAGNOSTIC_PREFIX = 'pool.health.latest:'
DIAGNOSTIC_REASONS = {
    'ok': '凭据与服务检测通过', 'invalid_credential': '凭据失效，请更新账号 JSON',
    'model_unavailable': '上游服务不可用', 'rate_limited': '上游限流，稍后重试',
    'timeout': '检测超时，稍后重试', 'incompatible': '上游响应暂无法确认',
    'upstream_error': '上游连接异常，稍后重试', 'unknown': '暂无法确认，请重试',
    'recovering': '恢复观察中',
    'credential_busy': '凭据维护占用或已变化，请重新检测',
    'credential_reauthentication_required': '网页凭据已失效，请更新账号 JSON',
    'probe_unavailable': '上游连接失败，请检查代理后重试',
    'proxy_unavailable': '账号没有健康出口，请检查代理节点后重新检测',
    'qualification_unavailable': '检测执行失败，请重新检测',
    'web_session_missing': '缺少网页会话 ST，请补充完整账号 JSON',
    'subscription_mismatch': '网页会话与实时订阅档位不一致',
    'subscription_unverified': '未核实 Free / Plus / Pro Lite / Pro 档位',
    'settings_unavailable': '无法核实共享配置，请重新检测',
    'upstream_challenge': '上游要求人机验证，等待自动换出口或管理员处理',
    'session_identity_mismatch': '网页身份与导入账号不一致',
    'account_disabled': '账号已停用',
}
STATE_LABELS = {'active': '使用中', 'holding': '到期保留', 'pending': '待付款',
                'paid': '待开通', 'legacy': '旧绑定', 'empty': '空位'}


def _accounts(conn):
    cur = conn.execute('SELECT * FROM accounts ORDER BY rowid')
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur]


def groups(conn):
    result = defaultdict(list)
    for row in _accounts(conn):
        result[store.account_identity_key(row)].append(row)
    return list(result.values())


def group_id(group):
    return min(row['account_id'] for row in group)


def resolve(conn, account_id):
    return next((g for g in groups(conn) if any(r['account_id'] == account_id for r in g)), None)


def _controls(conn):
    row = conn.execute('SELECT value FROM meta WHERE key=?', (CONTROL_KEY,)).fetchone()
    return json.loads(row[0]) if row else {}


def record_diagnostic(account, result, checked_at):
    """Persist descriptive evidence; never change admission, cooldown or seats."""
    if not account:
        return False
    key = DIAGNOSTIC_PREFIX + account['account_id']
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        current = conn.execute('SELECT token,credential_version FROM accounts WHERE account_id=?',
                               (account['account_id'],)).fetchone()
        if current != (account['token'], account['credential_version']):
            return False
        previous = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        if previous and json.loads(previous[0])['checked_at'] > checked_at:
            return False
        body = {k: result[k] for k in ('result', 'reason')}
        body.update(checked_at=checked_at, credential_version=account['credential_version'])
        conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (key, json.dumps(body)))
        # Capture only confirmed, currently unhealthy observations. Reads stay read-only.
        status = conn.execute('SELECT status FROM accounts WHERE account_id=?', (account['account_id'],)).fetchone()[0]
        if result['result'] != 'passed' and status in ('unhealthy', 'dead', 'degraded'):
            pool_health_evidence.remember(conn, account['account_id'], [pool_health_evidence.reason(
                'diagnostic', result['reason'], checked_at, account['credential_version'])])
        conn.commit()
        return True


def _claims(conn, group, now):
    token = group[0]['token']
    ids, tokens = {r['account_id'] for r in group}, {r['token'] for r in group}
    owners = seed_lifecycle._account_occupants(conn, token, '', now)
    result = {seed: {'email': '', 'user_id': '', 'entitlement_id': '', 'order_id': '',
                     'state': 'legacy', 'expires_at': None, 'solo': solo}
              for seed, solo in owners.items()}
    auth = {r[0]: r[1:] for r in conn.execute('SELECT seed,email,user_id FROM user_auth')}
    for seed, claim in result.items():
        if seed in auth:
            claim['email'], claim['user_id'] = auth[seed]
    formal = conn.execute('''SELECT s.entitlement_id,s.account_id,e.tier,a.email,a.seed,a.user_id
        FROM entitlement_seats s JOIN user_entitlements e ON e.entitlement_id=s.entitlement_id
        JOIN user_auth a ON a.user_id=e.user_id WHERE s.released=0''').fetchall()
    for eid, aid, tier, email, seed, uid in formal:
        if aid not in ids or seed not in result:
            continue
        seat = seat_store.get(conn, eid)
        source = seat_store.reservation_source(conn, seat, email, tier, now)
        if source is None:
            continue
        detail = seat_store.source_details(conn, source)
        result[seed].update(email=email, user_id=uid, entitlement_id=eid, order_id=source,
                            expires_at=detail[0][2], state='active' if now < detail[0][2] else 'holding')
    holds = conn.execute('''SELECT m.value,o.order_id,o.email,o.status,o.expires_at,a.seed
        FROM meta m JOIN orders o ON m.key=? || o.order_id
        LEFT JOIN user_auth a ON a.email=o.email WHERE o.status IN ('pending','paid')''',
                         (seed_lifecycle._RESERVATION_PREFIX,)).fetchall()
    for raw, oid, email, state, expiry, seed in holds:
        if json.loads(raw)['account'] not in tokens:
            continue
        key = seed or 'email:' + email
        if key in result and not result[key]['entitlement_id']:
            result[key].update(email=email, order_id=oid, state=state, expires_at=expiry)
    claims = []
    for index, (seed, row) in enumerate(sorted(result.items()), 1):
        claims.append({**row, 'id': anon_id(seed), 'position': index,
                       'label': STATE_LABELS[row['state']]})
    return claims


def snapshot(now=None):
    ts = int(time.time()) if now is None else int(now)
    catalog_store.get('plus-shared-1m')
    seed_lifecycle._fleet_health()
    with closing(store._connect()) as conn:
        conn.execute('BEGIN')
        from utils.antiban import state
        with store.account_identity_snapshot(conn), state.read_snapshot(conn):
            return on_conn(conn, ts)


def on_conn(conn, now):
    controls, rows = _controls(conn), []
    from utils.free_access import PREFIX
    free_mounts = defaultdict(list)
    auth = {uid: email for uid, email in conn.execute("SELECT user_id,email FROM user_auth WHERE status='active'")}
    for raw, uid in conn.execute('SELECT m.value,a.user_id FROM meta m JOIN user_auth a ON m.key=? || a.user_id '
                             "WHERE a.status='active'", (PREFIX,)):
        free_mounts[json.loads(raw)['account_id']].append(uid)
    test_mounts = defaultdict(list)
    for key, raw in conn.execute("SELECT key,value FROM meta WHERE key LIKE 'chat.test-access.v1:%'"):
        grant = json.loads(raw)
        uid = key.removeprefix('chat.test-access.v1:').rsplit(':', 1)[0]
        if grant.get('enabled') and uid in auth:
            test_mounts[grant['account_id']].append(uid)
    diagnostics = {key[len(DIAGNOSTIC_PREFIX):]: json.loads(raw) for key, raw in
                   conn.execute('SELECT key,value FROM meta WHERE key LIKE ?', (DIAGNOSTIC_PREFIX + '%',))}
    qualifications = {}
    import_batches = defaultdict(list)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='import_qualification_items'").fetchone():
        qualifications = {(aid, version): {'state': state, 'reason': reason, 'checked_at': checked,
                                          'credential_version': version}
                          for aid, version, state, reason, checked in conn.execute(
                              'SELECT account_id,credential_version,state,reason,checked_at FROM import_qualification_items ORDER BY rowid')}
        for batch_id, aid in conn.execute('SELECT DISTINCT batch_id,account_id FROM import_qualification_items'):
            import_batches[aid].append(batch_id)
    verdicts = {key.removeprefix(pool_health_evidence.VERDICT_PREFIX): json.loads(raw) for key, raw in
                conn.execute('SELECT key,value FROM meta WHERE key LIKE ?', (pool_health_evidence.VERDICT_PREFIX + '%',))}
    histories = {key[len(pool_health_evidence.HISTORY_PREFIX):]: json.loads(raw) for key, raw in
                 conn.execute('SELECT key,value FROM meta WHERE key LIKE ?', (pool_health_evidence.HISTORY_PREFIX + '%',))}
    from gateway.admin_pool import _tag_map
    sources = {'tags': True}
    try:
        tags = _tag_map(conn)
    except ValueError:
        tags = {}
        sources['tags'] = False

    generations = {key.removeprefix('pool.health.generation:'): int(value) for key, value in
                   conn.execute("SELECT key,value FROM meta WHERE key LIKE 'pool.health.generation:%'")}
    for group in groups(conn):
        ordered = sorted(group, key=store._representative_rank)
        # A qualifying credential must not be hidden by an older healthy label.
        eligible = [r for r in ordered if seed_lifecycle._account_healthy(r['token'], r['status'], now)]
        primary = (eligible or ordered)[0]
        token, aid = primary['token'], group_id(group)
        flags = [controls.get(r['account_id'], {}) for r in group]
        paused, archived = any(r.get('paused') for r in flags), any(r.get('archived') for r in flags)
        claims = _claims(conn, group, now)
        size = catalog_store.vehicle_size(conn, token, now)
        ids = [r['account_id'] for r in group]
        trials = [dict(zip(('email', 'phase'), r)) for r in conn.execute(
            'SELECT email,phase FROM experience_tasks WHERE depends_on_account=1 AND account_id IN (' +
            ','.join('?' for _ in ids) + ')', ids)]
        # Old in-flight reservations are counted too; completed tasks never mount forever.
        siblings = [r['token'] for r in group]
        trials += [dict(zip(('email', 'phase'), r)) for r in conn.execute(
            "SELECT COALESCE(a.email,''),'running' FROM trial_reservations r JOIN users u ON u.seed=r.seed "
            "LEFT JOIN user_auth a ON a.seed=r.seed WHERE r.status='reserved' AND u.current_account IN (" +
            ','.join('?' for _ in siblings) + ') AND NOT EXISTS '
            '(SELECT 1 FROM experience_tasks t WHERE t.reservation_id=r.res_id)', siblings)]
        pool_purpose = 'free' if primary['plan_type'] == 'free' else promotion_pool.purpose(conn, aid)
        benefit_users = promotion_pool.active_user_ids(conn, aid, now)
        free_users = {uid for r in group for uid in free_mounts[r['account_id']]}
        test_users = {uid for r in group for uid in test_mounts[r['account_id']]}
        mount_users = [{'user_id': uid, 'email': auth.get(uid, ''), 'sources': sources}
                       for uid, sources in sorted({uid: [name for name, members in (
                           ('benefits', benefit_users), ('free', free_users), ('test', test_users)) if uid in members]
                           for uid in benefit_users | free_users | test_users}.items())]
        for user in mount_users:
            rewards = list(conn.execute("SELECT r.expires_at FROM promotion_rewards r JOIN promotion_claims c ON c.id=r.claim_id WHERE c.user_id=? AND r.account_id IN (" + ','.join('?' for _ in ids) + ") AND r.status='active' AND r.expires_at>?", [user['user_id'], *ids, now]))
            user['expires_at'] = max((r[0] for r in rewards), default=None)
            if 'benefits' in user['sources'] and not rewards:
                user['sources'] = ['trial' if name == 'benefits' else name for name in user['sources']]
                window = conn.execute('SELECT w.expires_at FROM trial_windows w JOIN user_auth a ON a.email=w.email WHERE a.user_id=?', (user['user_id'],)).fetchone()
                user['expires_at'] = window[0] if window else None
        mounts = len(mount_users)
        vehicle = 'na' if pool_purpose != 'paid' else 'idle' if size is None else str(size) if size > 0 else 'unknown'
        offers = []
        for n in ((1, 3, 5) if pool_purpose == 'paid' and primary['plan_type'] in ('plus', 'pro') else ()):

            ok = False
            if not paused and not archived:
                ok = any(seed_lifecycle._candidate_denial(conn, r['token'], primary['plan_type'], '', n,
                         'solo' if n == 1 else 'shared', now, vehicle_size=n) is None for r in ordered)
            offers.append({'size': n, 'vacant': max(0, n - len(claims)) if ok else 0})
        healthy = bool(eligible)
        persisted = primary['status']
        probe = conn.execute('SELECT payload FROM account_probe_dimensions WHERE token=?', (token,)).fetchone()
        observed = json.loads(probe[0]) if probe else {}
        dims = observed.get('dimensions', {}) if observed.get('credential_version', generations.get(primary['account_id'], primary['credential_version'])) == primary['credential_version'] else {}
        dims = {key: {**value, 'checked_at': value.get('checked_at', observed.get('checked_at', 0))}
                for key, value in dims.items() if isinstance(value, dict) and key != 'memory_policy'}
        qualification = qualifications.get((primary['account_id'], primary['credential_version']))
        memory = dims.get('memory_policy', {})
        observations = [diagnostics[r['account_id']] for r in group if r['account_id'] in diagnostics
                        and diagnostics[r['account_id']]['credential_version'] == r['credential_version']]
        diagnostic = max(observations, key=lambda d: d['checked_at']) if observations else None
        if diagnostic:
            safe_reason = pool_health_evidence.reason('diagnostic', diagnostic['reason'])
            diagnostic = {**diagnostic, 'reason': safe_reason['code'] if safe_reason else diagnostic['reason'],
                          'label': safe_reason['label'] if safe_reason else DIAGNOSTIC_REASONS.get(diagnostic['reason'], '待核实')}
        if healthy:
            health, label = 'healthy', '正常'
        elif persisted == 'disabled':
            health, label = 'disabled', '已停用'
        elif persisted in ('unhealthy', 'dead'):
            health, label = 'failed', '凭据或服务异常'
        else:
            health, label = 'recovering', '暂不可用'
        health_reason = ''
        if not healthy:
            reasons = []
            if dims:
                reasons = [value.get('reason') for value in dims.values() if isinstance(value, dict)
                           and value.get('status') != 'ok']
            labels = {'token_expired': '凭据已过期，请更新账号 JSON',
                      'web_session_missing': '缺少网页会话，请更新 ST+AT JSON',
                      'settings_unavailable': '尚未核实共享配置，可重新检测',
                      'upstream_challenge': '上游要求人机验证，等待自动换出口或管理员处理',
                      'subscription_mismatch': '上游档位与导入信息不一致'}
            health_reason = next((labels[r] for r in reasons if r in labels),
                                 '尚未通过服务检测' if health == 'unverified' else '请查看检测结果或重新检测')
            if diagnostic and diagnostic['result'] != 'passed':
                health_reason = diagnostic['label']
            if persisted != 'disabled' and qualification and qualification['state'] in ('pending', 'running', 'retry_wait'):
                health, label = 'unverified', '入池检测中'
                health_reason = '正在核实身份、订阅与聊天服务'
            elif persisted != 'disabled' and qualification and qualification['state'] == 'rejected':
                health, label = 'failed', '入池检测失败'
                health_reason = DIAGNOSTIC_REASONS.get(qualification['reason'], '检测失败，请重新检测')
        vacant = next((o['vacant'] for o in offers if o['size'] == size), 0)
        display_slots = list(claims)
        if size and size > 0:
            display_slots += [{'position': i, 'state': 'empty', 'label': '空位', 'email': ''}
                              for i in range(len(claims) + 1, min(size, 50) + 1)]
        from utils.antiban import protection
        access_protection = protection.describe(token, conn=conn)
        from utils.antiban import circuit, cooldown
        circ = circuit.snapshot_circuit_state(token)
        mount_ready = (not paused and not archived and any(seed_lifecycle._candidate_denial(
            conn, r['token'], primary['plan_type'], '', 0, 'shared', now, trial=True) is None for r in ordered))
        accepts_new = mount_ready if pool_purpose in ('free', 'benefits') else any(o['vacant'] for o in offers)
        disabled = persisted == 'disabled'
        admission = 'archived' if archived else 'disabled' if disabled else 'paused' if paused else 'ready' if accepts_new else 'blocked'
        blockers = []
        if archived: blockers.append('已归档，不参与分配')
        if disabled: blockers.append('账号已停用')
        if paused: blockers.append('手动停止新增')
        if cooldown.get_next_available(token) > now: blockers.append('冷却中')
        if not healthy: blockers.append(health_reason or label)
        if vehicle not in ('idle', 'na', 'unknown') and len(claims) >= size: blockers.append('正式席位已满')
        if primary['plan_type'] not in ('free', 'plus', 'pro'): blockers.append('尚无对应销售档位')
        if not accepts_new and not blockers: blockers.append('当前车型或用途不满足分配条件')
        health_reasons = pool_health_evidence.current(primary, health, dims, diagnostic, qualification, access_protection, verdicts.get(primary['account_id']))
        fingerprint = primary.get('fingerprint') or '{}'
        fingerprint = json.loads(fingerprint) if isinstance(fingerprint, str) else fingerprint
        proxy = primary.get('proxy_url') or fingerprint.get('proxy_url') or ''
        egress = '出口-' + hashlib.sha256(proxy.encode()).hexdigest()[:10] if proxy else ''
        rows.append({'import_batches': sorted({batch for aid in ids for batch in import_batches[aid]}), 'egress': egress, 'created_at': primary.get('created_at') or 0,
                     'updated_at': primary.get('updated_at') or 0,
                     'credential_type': primary.get('token_type') or '未核实',
                     'pool_purpose': pool_purpose, 'vehicle': vehicle, 'mounts': mounts, 'mount_users': mount_users,
                     'physical_vacant': max(0, (size or 0) - len(claims)),
                     'health_reasons': health_reasons, 'dimensions': pool_health_evidence.public_dimensions(dims),
                     'admission': admission, 'blockers': blockers, 'disabled': disabled,
                     'nickname': primary.get('nickname') or '', 'group': primary.get('group_name') or '',
                     'tags_available': sources['tags'], 'tags': sorted({tag for r in group for tag in tags.get(anon_id(r['token']), []) + tags.get(r['account_id'], [])}),
                     'circuit': circ.get('state', 'CLOSED'), 'backoff_level': circ.get('backoff_level', 0),
                     'protection': access_protection, 'id': aid, 'operation_id': primary['account_id'], 'email': primary.get('real_email') or '',
                     'note': next((r.get('note') for r in ordered if r.get('note')), ''),
                     'tier': primary.get('plan_type') or 'unknown', 'health': health, 'health_label': label,
                     'health_reason': health_reason,
                     'last_check': max(primary.get('last_health_check') or 0, memory.get('checked_at') or 0,
                                       diagnostic['checked_at'] if diagnostic else 0),
                     'diagnostic': diagnostic,
                     'credential_count': len(group), 'paused': paused, 'archived': archived,
                     'size': size, 'used': len(claims), 'vacant': vacant, 'seats': display_slots,
                     'trials': trials, 'offers': offers,
                     'free_mounts': len(free_users),
                     'accepts_new': accepts_new,
                     'purpose': '公益共享 · 不限人数' if pool_purpose == 'free' else '福利体验 · 挂载共享' if pool_purpose == 'benefits' else '待自动组车' if size is None else '独享' if size == 1 else
                                f'{size} 人拼车' if size > 1 else '车型待核实'})
    supply = []
    for tier in ('plus', 'pro'):
        fleet = [r for r in rows if r['tier'] == tier and not r['archived']]
        supply.append({'tier': tier, 'accounts': len(fleet),
                       'paid': sum(r['pool_purpose'] == 'paid' for r in fleet),
                       'benefits': sum(r['pool_purpose'] == 'benefits' for r in fleet),
                       'idle': sum(r['vehicle'] == 'idle' and r['accepts_new'] for r in fleet),
                       'offers': [{'size': n,
                                   'existing': sum(o['vacant'] for r in fleet if r['size'] == n for o in r['offers'] if o['size'] == n),
                                   'potential': sum(o['vacant'] for r in fleet for o in r['offers'] if o['size'] == n)}
                                  for n in (1, 3, 5)]})
    free_fleet = [r for r in rows if r['tier'] == 'free' and not r['archived']]
    return {'sources': sources, 'rows': rows, 'health_history': pool_health_evidence.catalogue([r for r in rows if not r['archived']], histories), 'supply': supply, 'generated_at': now, 'available': True,
            'free_supply': {'accounts': len(free_fleet), 'ready': sum(r['accepts_new'] for r in free_fleet),
                            'mounts': sum(r['free_mounts'] for r in free_fleet)}}


def retirement_blocker(conn, token, now):
    """Retiring an identity cannot detach active grants or executing requests."""
    if seed_lifecycle._account_occupancy(conn, token, '', now)[0] or seed_lifecycle._account_has_open_trial(conn, token):
        return '仍有有效席位、订单占位或在途试用，暂不能退出号池'
    siblings = store.sibling_account_tokens(conn, token)
    ids = [r[0] for r in conn.execute('SELECT account_id FROM accounts WHERE token IN (' + ','.join('?' for _ in siblings) + ')', siblings)]
    for aid in ids:
        if promotion_pool.active_users(conn, aid, now) or conn.execute(
                "SELECT 1 FROM promotion_rewards WHERE account_id=? AND status='active' AND expires_at>?", (aid, now)).fetchone():
            return '仍有有效福利或试用挂载，请先停止新增并等待权益结束'
        if conn.execute("SELECT 1 FROM usage_details WHERE account_id=? AND outcome='processing'", (aid,)).fetchone() or conn.execute(
                'SELECT 1 FROM credential_leases WHERE account_id=? AND expires_at>?', (aid, now)).fetchone():
            return '仍有在途任务，暂不能退出号池'
    from utils.antiban import concurrency
    if concurrency.in_flight(token):
        return '仍有在途请求，暂不能退出号池'
    return None


def control(account_id, action, note=None, actor='admin'):
    if not isinstance(action, str) or action not in ('pause', 'resume', 'archive', 'unarchive', 'note'):
        raise ValueError('不支持的操作')
    if note is not None and (not isinstance(note, str) or len(note) > 200):
        raise ValueError('备注最多 200 字')
    catalog_store.get('plus-shared-1m')
    seed_lifecycle._fleet_health()
    with store._WRITE_LOCK, closing(store._connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        group = resolve(conn, account_id)
        if not group:
            raise ValueError('账号不存在')
        if action == 'archive':
            blocker = retirement_blocker(conn, group[0]['token'], int(time.time()))
            if blocker:
                raise ValueError(blocker)
        controls = _controls(conn)
        for row in group:
            state = controls.setdefault(row['account_id'], {})
            if action in ('pause', 'resume'):
                state['paused'] = action == 'pause'
            elif action in ('archive', 'unarchive'):
                state['archived'] = action == 'archive'
                state['paused'] = True  # Restoring never silently resumes supply.
            else:
                conn.execute('UPDATE accounts SET note=? WHERE account_id=?', (note or '', row['account_id']))
            state['last_action'], state['updated_at'] = action, int(time.time())
            state['events'] = (state.get('events', []) + [{'action': action, 'at': state['updated_at'],
                                                         'actor': actor}])[-50:]
        conn.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (CONTROL_KEY, json.dumps(controls)))
        conn.commit()
