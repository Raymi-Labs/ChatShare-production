"""Safe descriptive health evidence. Never probes, admits or changes account health."""
import hashlib
import json
import re

VERDICT_PREFIX = 'pool.health.verdict:'
HISTORY_PREFIX = 'pool.health.reasons.v1:'
# These are observations, not account faults. In particular quota is not health.
NON_FAULTS = frozenset({'ok', 'not_probed', 'not_applicable', 'verification_pending',
                        'capability_exhausted', 'quota_exhausted', 'quota_exceeded',
                        'usage_limit_reached', 'account_disabled'})
RETIRED_SETTINGS_REASONS = frozenset({'settings_unavailable', 'settings_unrecognized',
    'setting_write_rejected', 'setting_not_verified_off', 'settings_changed', 'memory_policy_unverified'})
SOURCES = {'diagnostic': '账号检测', 'qualification': '入池检测', 'credential': '凭据',
           'service': '服务', 'memory_policy': '共享配置', 'subscription': '订阅',
           'maintenance_st': 'ST维护', 'maintenance_rt': 'RT维护', 'protection': '运行保护',
           'fleet': '健康检测'}
LABELS = {'token_expired': '凭据已过期', 'auth_failed': '凭据鉴权失败',
          'session_expired': '网页会话已过期', 'network_error': '连接异常',
          'recovering': '恢复观察中', 'upstream_challenge': '上游要求验证'}


def reason(source, code, checked_at=0, version=None):
    if source == 'memory_policy' or not code or code in NON_FAULTS or code in RETIRED_SETTINGS_REASONS:
        return None
    # Unknown reason codes are supported, arbitrary upstream text is never a label.
    raw = str(code)
    safe = raw if re.fullmatch(r'[a-z][a-z0-9_]{0,79}', raw) else 'unclassified_' + hashlib.sha256(raw.encode()).hexdigest()[:12]
    source = source if source in SOURCES else 'fleet'
    from utils.pool_inventory import DIAGNOSTIC_REASONS
    label = LABELS.get(safe) or DIAGNOSTIC_REASONS.get(safe) or safe
    return {'key': source + ':' + safe, 'code': safe, 'source': source,
            'label': SOURCES[source] + ' · ' + label, 'checked_at': checked_at or 0,
            'credential_version': version}


def remember(conn, account_id, entries):
    """Called in the writer's existing transaction; only compact safe reason history."""
    entries = [e for e in entries if e]
    if not entries:
        return
    key = HISTORY_PREFIX + account_id
    old = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    history = json.loads(old[0]) if old else {}
    for entry in entries:
        previous = history.get(entry['key'], {})
        first = min(previous.get('first_seen', entry['checked_at']), entry['checked_at'])
        last = max(previous.get('last_seen', 0), entry['checked_at'])
        latest = entry if entry['checked_at'] >= previous.get('last_seen', 0) else previous
        history[entry['key']] = {**latest, 'first_seen': first, 'last_seen': last}
    conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (key, json.dumps(history)))


def record_verdict(account, verdict):
    """Keep the health algorithm's root reason even when no dimensions exist."""
    from utils import store
    from contextlib import closing
    if not account or not account.get('account_id') or not account.get('token') or not verdict.get('checked_at'):
        return
    with store._WRITE_LOCK, closing(store._connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        current = conn.execute('SELECT token,credential_version,status FROM accounts WHERE account_id=?', (account['account_id'],)).fetchone()
        if not current or current[:2] != (account['token'], account['credential_version']) or current[2] != verdict['status']:
            return
        item = reason('fleet', verdict.get('reason'), verdict['checked_at'], account['credential_version'])
        if not item or current[2] == 'healthy':
            conn.execute('DELETE FROM meta WHERE key=?', (VERDICT_PREFIX + account['account_id'],))
            return
        conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (VERDICT_PREFIX + account['account_id'], json.dumps(item)))
        if current[2] in ('unhealthy', 'dead', 'degraded'):
            remember(conn, account['account_id'], [item])


def current(primary, health, dims, diagnostic, qualification, protection, verdict=None):
    """Project reasons only after existing inventory rules found unavailable health.

    Optional failed maintenance never becomes a new health verdict. Capabilities
    are deliberately absent. Credential version is checked at every source.
    """
    if health in ('healthy', 'disabled'):
        return []
    version = primary['credential_version']
    entries = []
    def add(source, value):
        if not value or value.get('credential_version', version) != version:
            return
        item = reason(source, value.get('reason'), value.get('checked_at', 0), version)
        if item:
            entries.append(item)
    if verdict and verdict.get('credential_version') == version:
        add('fleet', {**verdict, 'reason': verdict['code']})
    if diagnostic and diagnostic.get('result') != 'passed':
        add('diagnostic', diagnostic)
    if qualification and qualification.get('state') == 'rejected':
        add('qualification', qualification)
    for name in ('credential', 'service', 'subscription'):
        value = dims.get(name) or {}
        # An optional probe being unknown must not be blamed for a different fault.
        if value.get('status') == 'failed':
            add(name, value)
    meta = json.loads(primary.get('refresh_info') or '{}')
    maintenance = meta.get('maintenance') or {}
    channels = maintenance.get('channels') or {maintenance.get('kind', 'st'): maintenance}
    for kind, value in channels.items():
        # RT failure with a usable ST is not a reason to stop this account.
        bundle = meta.get('credential_set') or {}
        if kind == 'rt' and bundle.get('session_token'):
            continue
        if kind in ('st', 'rt') and value.get('state') in ('reauth_required', 'refresh_uncertain'):
            add('maintenance_' + kind, value)
    if protection.get('manual'):
        from utils.antiban import protection as gate
        saved = gate.snapshot(primary['token'])
        add('protection', {'reason': saved.get('manual_reason'), 'checked_at': saved.get('updated_at', 0)})
    return list({e['key']: e for e in entries}.values())


def catalogue(rows, history):
    """Counts are unique accounts per cause; multiple causes can overlap."""
    merged = {}
    counts = {}
    for row in rows:
        for entry in row['health_reasons']:
            counts.setdefault(entry['key'], set()).add(row['id'])
            merged[entry['key']] = entry
    for entries in history.values():
        for entry in entries.values():
            if not reason(entry['source'], entry['code']):
                continue
            merged[entry['key']] = {**entry, **merged.get(entry['key'], {})}
    return sorted(({**entry, 'count': len(counts.get(key, set()))} for key, entry in merged.items()),
                  key=lambda e: (-e['count'], e['label']))


def public_dimensions(dimensions):
    """Only documented status facts leave the server, never upstream payloads."""
    result = {}
    for source in ('credential', 'service', 'subscription'):
        value = dimensions.get(source)
        if not isinstance(value, dict):
            continue
        entry = reason(source, value.get('reason'), value.get('checked_at'), value.get('credential_version'))
        result[source] = {'status': value.get('status') if value.get('status') in
                          ('ok', 'failed', 'unknown', 'not_applicable', 'refresh_pending') else 'unknown',
                          'reason': entry['code'] if entry else '',
                          'label': entry['label'] if entry else '已通过' if value.get('status') == 'ok' else '尚无有效结论',
                          'checked_at': value.get('checked_at', 0),
                          'credential_version': value.get('credential_version')}
    return result
