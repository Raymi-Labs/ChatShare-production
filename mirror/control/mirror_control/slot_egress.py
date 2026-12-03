"""One private egress record per VM, derived from allowlisted proxy metadata."""
from dataclasses import replace
from urllib.parse import quote, urlsplit

from . import audit, identity
from . import slot_observability as snapshots


def proxy_url(proxy):
    if proxy.get('scheme') not in ('socks5', 'socks5h'):
        raise ValueError('proxy_scheme_invalid')
    host = str(proxy.get('host') or '')
    if not host or any(c in host for c in '/@?# \\'):
        raise ValueError('proxy_host_invalid')
    port = int(proxy.get('port') or 0)
    if not 1 <= port <= 65535:
        raise ValueError('proxy_port_invalid')
    username, password = str(proxy.get('username') or ''), str(proxy.get('password') or '')
    if not username or not password:
        raise ValueError('proxy_auth_missing')
    auth = quote(username, safe='') + ':' + quote(password, safe='') + '@' if username or password else ''
    authority = '[' + host + ']' if ':' in host else host
    return f'socks5h://{auth}{authority}:{port}'


def _save(conn, sid, proxy, data, at, *, relay='', approved=False, actor='slot-worker', expected_revision=None):
    sid = snapshots.identifier(sid)
    url = relay or proxy_url(proxy)
    parsed = urlsplit(url)
    if parsed.scheme != 'socks5h' or not parsed.hostname or not parsed.port:
        raise ValueError('proxy_route_invalid')
    eid = 'g-slot-' + sid
    snapshot = conn.execute('SELECT * FROM slot_snapshots WHERE slot_id=?', (sid,)).fetchone()
    existing_id = snapshot['egress_id'] if snapshot else ''
    row = conn.execute('SELECT * FROM egress WHERE egress_id=?', (existing_id or eid,)).fetchone()
    if row:
        eid = row['egress_id']
    observed_ip = data.get('exit_ip') or ''
    observed_tz = data.get('proxy_timezone') or ''
    identity_drift = bool(row and ((observed_ip and row['exit_ip'] and row['exit_ip'] != observed_ip)
                                   or (observed_tz and row['timezone'] and row['timezone'] != observed_tz)))
    if expected_revision is not None:
        current = conn.execute('SELECT revision FROM slot_snapshots WHERE slot_id=?', (sid,)).fetchone()
        if not current or current['revision'] != expected_revision:
            raise ValueError('egress_revision_changed')
    route_changed = bool(row and row['url'] != url)
    metadata_drift = bool(snapshot and row and any(snapshot[k] != data.get(k, snapshot[k]) for k in ('proxy_id', 'proxy_host', 'proxy_port', 'proxy_scheme')))
    drift = identity_drift or route_changed or metadata_drift or bool(snapshot and snapshot['last_error'] == 'egress_drift')
    if drift and not approved:
        # Keep approved route and account bindings untouched. The snapshot marks
        # the observed drift; only an explicit operator approval can publish it.
        conn.execute('UPDATE slot_snapshots SET last_error=?,exit_ip=?,proxy_timezone=? WHERE slot_id=?', ('egress_drift', observed_ip, observed_tz, sid))
        audit.record_on(conn, actor, 'slot.egress.drift', sid, 'observation differs from approved identity', at)
        return eid, observed_ip, observed_tz, True
    ip = observed_ip or (row['exit_ip'] if row else '')
    timezone = observed_tz or (row['timezone'] if row else '')
    changed = bool(row and drift)
    conn.execute("INSERT INTO egress(egress_id,url,label,max_accounts,state,created_at,exit_ip,timezone) "
                 "VALUES (?,?,?,50,'active',?,?,?) ON CONFLICT(egress_id) DO UPDATE SET url=excluded.url,"
                 "exit_ip=excluded.exit_ip,timezone=excluded.timezone", (eid, url, sid, at, ip, timezone))
    if changed:
        if conn.execute('SELECT 1 FROM accounts WHERE egress_id=? AND slot_id<>?', (eid, sid)).fetchone():
            raise ValueError('shared_egress_rebind_required')
        for account in conn.execute('SELECT * FROM accounts WHERE egress_id=? AND slot_id=?', (eid, sid)).fetchall():
            profile = identity.from_row(account)
            if profile is None:
                raise ValueError('profile_required')
            profile = replace(profile, timezone=timezone)
            profile.validate()
            conn.execute("UPDATE accounts SET client_profile=?,client_profile_at=?,slot_state='unverified' WHERE account_id=?", (profile.as_json(), at, account['account_id']))
        conn.execute("UPDATE slot_snapshots SET revision=revision+1,last_error='' WHERE slot_id=?", (sid,))
        conn.execute('UPDATE accounts SET binding_revision=binding_revision+1,serving_revision=serving_revision+1,'
                     'revision=revision+1 WHERE slot_id=? AND egress_id=?', (sid, eid))
        conn.execute('UPDATE account_credentials SET binding_revision=(SELECT binding_revision FROM accounts WHERE accounts.account_id=account_credentials.account_id) '
                     'WHERE account_id IN (SELECT account_id FROM accounts WHERE slot_id=? AND egress_id=?) '
                     'AND binding_revision=(SELECT binding_revision-1 FROM accounts WHERE accounts.account_id=account_credentials.account_id) AND version=(SELECT MAX(c.version) FROM account_credentials c WHERE c.account_id=account_credentials.account_id)', (sid, eid))
    if not row or changed:
        audit.record_on(conn, actor, 'slot.egress.sync', sid, 'created' if not row else 'approved', at)
    return eid, ip, timezone, False


def save_on(conn, sid, proxy, data, at, *, relay=''):
    eid, ip, timezone, drift = _save(conn, sid, proxy, data, at, relay=relay)
    return eid, ip, timezone


def approve_on(conn, sid, proxy, data, at, *, actor, confirmed, expected_revision, relay='', runtime=None):
    if not confirmed:
        raise ValueError('approval_required')
    if (not runtime or runtime.get('runtime_ready') is not True
            or runtime.get('timezone') != data.get('proxy_timezone') or runtime.get('proxy_id') != data.get('proxy_id')
            or not data.get('exit_ip') or runtime.get('exit_ip') != data['exit_ip']
            or runtime.get('observed_timezone') != data.get('proxy_timezone')):
        raise ValueError('runtime_identity_unverified')
    eid, ip, timezone, drift = _save(conn, sid, proxy, data, at, relay=relay, approved=True,
                                      actor=actor, expected_revision=expected_revision)
    if drift:
        raise ValueError('egress_drift')
    return eid, ip, timezone
