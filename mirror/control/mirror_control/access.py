"""Mirror-owned access grants. Business callers cannot read upstream credentials."""
import hashlib
import json
import secrets
from . import public_benefit as runtime, public_pool_policy, serviceability, audit
from .errors import Denied, SoldOut
from .db import queue_audit


def create_on(c, client_id, subject_ref, tier, expires_at, request_key, at):
    from .commerce import require_allowed_on
    require_allowed_on(c,client_id,subject_ref)
    body=json.dumps([subject_ref,tier,expires_at],separators=(',',':'))
    previous=c.execute('SELECT * FROM access_grants WHERE client_id=? AND request_key=?',(client_id,request_key)).fetchone()
    if previous:
        if previous['request_body']!=body: raise ValueError('idempotency_conflict')
        return get_on(c,client_id,previous['grant_id'])
    if expires_at<=at or tier not in ('free','plus','pro'):raise ValueError('invalid_grant')
    from .public_drain import require_open_on
    require_open_on(c)
    # Namespace is explicit; subjects with the same external ID never collide across clients.
    subject=hashlib.sha256(json.dumps([client_id,subject_ref],separators=(',',':')).encode()).hexdigest()
    digest=runtime._digest(subject)
    c.execute('INSERT OR IGNORE INTO pb_visitors VALUES (?,?)',(digest,at))
    existing=c.execute('SELECT * FROM pb_leases WHERE visitor_hash=? AND tier=? AND released_at IS NULL',(digest,tier)).fetchone()
    if existing and existing['expires_at']>at:raise ValueError('active_grant_exists')
    runtime.sweep_on(c,at)
    previous_account=c.execute('SELECT account_id FROM pb_leases WHERE visitor_hash=? AND tier=? ORDER BY created_at DESC,rowid DESC LIMIT 1',(digest,tier)).fetchone()
    managed={r[0] for r in c.execute('SELECT account_id FROM commerce_inventory')}
    commercial=public_pool_policy.commercial_ids_on(c)
    candidates=[r for r in runtime._eligible_on(c,at) if r['tier']==tier and r['account_id'] not in managed and (commercial is None or r['account_id'] in commercial) and (not previous_account or r['account_id']==previous_account[0])]
    if not candidates:raise SoldOut('没有可用账号')
    occupied=dict(c.execute('SELECT account_id,COUNT(*) FROM pb_leases WHERE released_at IS NULL GROUP BY account_id'))
    account=runtime.select_account_on(c,candidates,occupied,account_limit=runtime.DEFAULT_ACCOUNT_LIMIT)['account_id']
    c.execute('INSERT INTO pb_owners(visitor_hash,account_id) VALUES (?,?) ON CONFLICT DO NOTHING',(digest,account))
    owner=c.execute('SELECT id FROM pb_owners WHERE visitor_hash=? AND account_id=?',(digest,account)).fetchone()[0]
    gid=secrets.token_urlsafe(24)
    c.execute('INSERT INTO pb_leases(lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at,expires_at) VALUES (?,?,?,?,?,?,?,?)',(gid,owner,digest,account,tier,at,at,expires_at))
    c.execute('INSERT INTO access_grants VALUES (?,?,?,?,?)',(gid,client_id,subject_ref,request_key,body))
    audit.record_on(c,client_id,'access.create',gid,'grant created',at)
    return get_on(c,client_id,gid)


def get_on(c,client_id,gid):
    r=c.execute('SELECT l.lease_id AS grant_id,l.tier,l.expires_at,l.released_at FROM pb_leases l JOIN access_grants g ON g.grant_id=l.lease_id WHERE g.client_id=? AND g.grant_id=?',(client_id,gid)).fetchone()
    if not r:raise Denied('授权不存在')
    return dict(r)


def health_on(c,client_id,gid,at):
    """Read existing observations only; no customer-triggered upstream probes."""
    grant=get_on(c,client_id,gid)
    if grant['released_at'] is not None or grant['expires_at']<=at:
        return {'status':'expired','message':'授权已结束，续费前不能访问镜像。','checked_at':None}
    r=c.execute('SELECT a.status,h.state,h.checked_at FROM pb_leases l JOIN accounts a USING(account_id) LEFT JOIN account_health h USING(account_id) WHERE l.lease_id=?',(gid,)).fetchone()
    checked=r['checked_at'] or None
    if r['status']!='active':return {'status':'maintenance','message':'原账号正在维护，请联系管理员；绑定不会自动更换。','checked_at':checked}
    if not checked or not 0<=at-checked<=10800:
        return {'status':'unknown','message':'尚无近期健康观察，请以实际使用结果为准。','checked_at':checked}
    state=r['state']
    if state=='ok':status,message='healthy','最近一次账号检查正常。'
    elif state in ('session_dead','anonymous_credential','no_credential','api_mismatch'):
        status,message='login_required','账号需要管理员重新登录或修复凭据；请联系管理员处理原账号。'
    elif state in ('rate_limited','soft_limited'):
        status,message='limited','上游暂时限制部分请求，请稍后再试，避免连续刷新或重复提交。'
    elif state in ('cf_challenge','egress_drift','unreachable','upstream_error','absent'):
        status,message='unavailable','账号连接或上游服务异常，请联系管理员；不会自动更换账号。'
    else:status,message='unknown','最近检查未能确认账号状态，请稍后查看。'
    return {'status':status,'message':message,'checked_at':checked}


def ticket_on(c,client_id,gid,at):
    grant=get_on(c,client_id,gid)
    if grant['released_at'] is not None or grant['expires_at']<=at:raise Denied('授权已到期')
    ticket=secrets.token_urlsafe(32)
    c.execute('INSERT INTO pb_tickets VALUES (?,?,?,NULL)',(runtime._digest(ticket),gid,min(at+60,grant['expires_at'])))
    return ticket


def revoke_on(c,client_id,gid,at):
    grant=get_on(c,client_id,gid)
    reason=c.execute('SELECT release_reason FROM pb_leases WHERE lease_id=?',(gid,)).fetchone()[0]
    if reason=='revoked':return grant
    audit.record_on(c,client_id,'access.revoke',gid,'grant revoked',at)
    queue_audit(c,actor='client:'+client_id,action='seat.released',object_type='grant',object_id=gid,detail={'reason':'revoked'},at=at)
    c.execute("UPDATE pb_leases SET released_at=?,release_reason='revoked' WHERE lease_id=?",(at,gid))
    from .commerce import release_empty_on
    release_empty_on(c,at)
    return get_on(c,client_id,gid)


def renew_on(c,client_id,gid,expected_expires_at,expires_at,at):
    grant=get_on(c,client_id,gid)
    if c.execute('SELECT 1 FROM commerce_grants WHERE grant_id=?',(gid,)).fetchone():raise ValueError('use_commerce_renewal')
    if expires_at<=at or expires_at<expected_expires_at:raise ValueError('invalid_expiry')
    row=c.execute('SELECT release_reason FROM pb_leases WHERE lease_id=?',(gid,)).fetchone()
    if row[0] not in ('','expired'):raise Denied('已撤销的授权不可续期')
    if grant['expires_at']==expires_at:return grant
    if grant['expires_at']!=expected_expires_at:raise ValueError('grant_changed')
    occupied=c.execute('SELECT 1 FROM pb_leases newer JOIN pb_leases old ON newer.visitor_hash=old.visitor_hash AND newer.tier=old.tier WHERE old.lease_id=? AND newer.lease_id<>? AND newer.released_at IS NULL',(gid,gid)).fetchone()
    if occupied:raise ValueError('active_grant_exists')
    c.execute("UPDATE pb_leases SET expires_at=?,released_at=NULL,release_reason='' WHERE lease_id=?",(expires_at,gid))
    audit.record_on(c,client_id,'access.renew',gid,'grant renewed',at)
    return get_on(c,client_id,gid)
