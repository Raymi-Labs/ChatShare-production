"""Commercial seat inventory. Call mutations inside Db BEGIN IMMEDIATE transactions."""
import hashlib
import json
import secrets
import sqlite3

from . import access, audit, public_pool_policy, serviceability
from . import public_benefit as runtime
from .db import queue_audit
from .errors import Denied, SoldOut

LIMITS={'shared_5':5,'shared_3':3,'exclusive':1}
SHARED=('shared_3','shared_5')
RETENTION={86400:0,604800:86400,2592000:259200}

class ActivationPending(Exception):
    """A reserved account needs a fresh observation, not a refund decision."""


class SelectionSoldOut(SoldOut):
    """Evidence from the failed allocation snapshot, before transaction rollback."""
    def __init__(self, evidence):
        super().__init__('没有可用席位')
        self.evidence = evidence


def _duration(value):
    if type(value) is not int or value not in RETENTION: raise ValueError('invalid_duration')
    return RETENTION[value]

def _payload(*values): return json.dumps(values,separators=(',',':'))
def _request(c,client,kind,key,body):
    if not key or len(key)>128: raise ValueError('invalid_request_key')
    r=c.execute('SELECT * FROM commerce_requests WHERE client_id=? AND kind=? AND request_key=?',(client,kind,key)).fetchone()
    if r and r['body']!=body: raise ValueError('idempotency_conflict')
    return r

def _record(c,client,kind,key,body,result_id,result=None):
    c.execute('INSERT INTO commerce_requests VALUES (?,?,?,?,?,?)',(client,kind,key,body,result_id,json.dumps(result) if result else None))

def _subject(client,subject): return runtime._digest(hashlib.sha256(_payload(client,subject).encode()).hexdigest())

def require_allowed_on(c,client,subject):
    if c.execute('SELECT 1 FROM commerce_subject_bans WHERE client_id=? AND subject_ref=?',(client,subject)).fetchone():
        raise Denied('账号已停用')


def ban_subject_on(c,client,subject,request_key,at):
    if _request(c,client,'ban_subject',request_key,_payload(subject)):
        return {'banned':True}
    c.execute('INSERT OR IGNORE INTO commerce_subject_bans VALUES (?,?,?)',(client,subject,at))
    c.execute("UPDATE commerce_reservations SET state='cancelled' WHERE client_id=? AND subject_ref=? AND state='reserved'",(client,subject))
    for (gid,) in c.execute(
        "SELECT g.grant_id FROM access_grants g JOIN pb_leases l ON l.lease_id=g.grant_id "
        "WHERE g.client_id=? AND g.subject_ref=? AND (l.released_at IS NULL OR l.release_reason='expired')",
        (client,subject)).fetchall():
        access.revoke_on(c,client,gid,at)
        c.execute("UPDATE pb_leases SET release_reason='admin_maintenance' WHERE lease_id=?",(gid,))
        for (task,) in c.execute("SELECT task_id FROM pb_tasks WHERE lease_id=? AND state='running'",(gid,)).fetchall():
            runtime.finish_task_on(c,gid,task,'cancelled',at)
            queue_audit(c,actor='client:'+client,action='admin.action',object_type='task',object_id=task,
                        detail={'operation_id':request_key,'operation':'commercial.task.cancel','reason':'user_banned','upstream_terminal':'unknown'},at=at)
        c.execute("UPDATE pb_task_recovery SET outcome='admin_cancelled',released_at=?,reason='unproven' "
                  "WHERE task_id IN (SELECT task_id FROM pb_tasks WHERE lease_id=?) AND released_at IS NULL",(at,gid))
    release_empty_on(c,at)
    audit.record_on(c,client,'commerce.subject_ban',subject,request_key,at)
    queue_audit(c,actor='client:'+client,action='admin.action',object_type='subject',object_id=subject,
                detail={'operation_id':request_key,'operation':'commerce.subject_ban'},at=at)
    _record(c,client,'ban_subject',request_key,_payload(subject),subject)
    return {'banned':True}

def occupied_on(c,account_id,at,exclude_grant=None,exclude_reservation=None):
    return sum(occupancy_on(c,account_id,at,exclude_grant,exclude_reservation).values())


def occupancy_on(c,account_id,at,exclude_grant=None,exclude_reservation=None):
    leases=c.execute("SELECT COUNT(*) FROM pb_leases l LEFT JOIN commerce_grants g ON g.grant_id=l.lease_id WHERE l.account_id=? AND l.lease_id<>? AND ((l.released_at IS NULL AND l.expires_at>?) OR (g.retain_until>? AND l.release_reason IN ('','expired')))",(account_id,exclude_grant or '',at,at)).fetchone()[0]
    holds=c.execute("""SELECT COUNT(*) FROM commerce_reservations r
        LEFT JOIN commerce_renewal_reservations rr USING(reservation_id)
        LEFT JOIN pb_leases l ON l.lease_id=rr.grant_id
        LEFT JOIN commerce_grants g ON g.grant_id=rr.grant_id
        WHERE r.account_id=? AND r.reservation_id<>? AND r.state='reserved' AND r.reserved_until>?
        AND NOT (rr.grant_id IS NOT NULL AND l.lease_id<>? AND
          ((l.released_at IS NULL AND l.expires_at>?) OR (g.retain_until>? AND l.release_reason IN ('','expired'))))""",
        (account_id,exclude_reservation or '',at,exclude_grant or '',at,at)).fetchone()[0]
    # 公益租约写在同一张 `pool_leases` 里（见 `pool_store.py`）。商业选号若不算
    # 这一份，就会把一个已经被公益用户坐着的位子再卖一次——这是 I1 的跨站破口，
    # 也是"合并账本"之后唯一会让商业用户撞见陌生人的路径。
    try:
        shared=c.execute("SELECT COUNT(*) FROM pool_leases WHERE site='public'"
            " AND account_id=? AND released_at IS NULL AND expires_at>?",
            (account_id,at)).fetchone()[0]
    except sqlite3.OperationalError as error:
        # 迁移之前的库没有这张表。只吞"表不存在"；其它错误照常抛出。
        if 'no such table' not in str(error):raise
        shared=0
    return {'commercial_or_retained':leases,'reserved':holds,'public':shared}

def tasks_pending_on(c,account_id):
    return bool(c.execute("SELECT 1 FROM pb_tasks t JOIN pb_leases l USING(lease_id) "
        "LEFT JOIN pb_task_recovery r USING(task_id) WHERE l.account_id=? "
        "AND (t.state='running' OR (r.task_id IS NOT NULL AND r.released_at IS NULL)) LIMIT 1",
        (account_id,)).fetchone())


def enroll_on(c,account_id,at):
    row=c.execute('SELECT tier,purpose FROM accounts WHERE account_id=?',(account_id,)).fetchone()
    if not row:raise Denied('账号不存在')
    if row['tier'] not in ('plus','pro') or row['purpose']!='paid':raise ValueError('invalid_inventory_account')
    c.execute('INSERT OR IGNORE INTO commerce_inventory(account_id,enrolled_at) VALUES (?,?)',(account_id,at))


def _set_type_on(c,account_id,pool_policy,at):
    old=c.execute('SELECT pool_policy FROM commerce_policies WHERE account_id=?',(account_id,)).fetchone()
    if (old[0] if old else None)==pool_policy:return
    if pool_policy is None:c.execute('DELETE FROM commerce_policies WHERE account_id=?',(account_id,))
    else:c.execute('INSERT INTO commerce_policies VALUES (?,?,?) ON CONFLICT(account_id) DO UPDATE SET pool_policy=excluded.pool_policy,updated_at=excluded.updated_at',(account_id,pool_policy,at))
    c.execute('UPDATE commerce_inventory SET generation=generation+1 WHERE account_id=?',(account_id,))
    c.execute('UPDATE accounts SET serving_revision=serving_revision+1 WHERE account_id=?',(account_id,))


def set_policy_on(c,account_id,pool_policy,at):
    if pool_policy not in (*LIMITS,'unassigned'):raise ValueError('invalid_pool_policy')
    if not c.execute('SELECT 1 FROM accounts WHERE account_id=?',(account_id,)).fetchone():raise Denied('账号不存在')
    old=c.execute('SELECT pool_policy FROM commerce_policies WHERE account_id=?',(account_id,)).fetchone()
    value=None if pool_policy=='unassigned' else pool_policy
    if (not old or old[0]!=value) and (occupied_on(c,account_id,at) or tasks_pending_on(c,account_id)):
        raise ValueError('account_occupied')
    if pool_policy=='exclusive' and (not old or old[0]!='exclusive'):
        historical=c.execute('SELECT 1 FROM pb_leases WHERE account_id=? LIMIT 1',(account_id,)).fetchone()
        clean=c.execute('SELECT 1 FROM commerce_hygiene_checks WHERE account_id=?',(account_id,)).fetchone()
        if historical and not clean:raise ValueError('exclusive_hygiene_required')
    if old and old[0]=='exclusive' and value!='exclusive':
        if not c.execute('SELECT 1 FROM commerce_hygiene_checks WHERE account_id=?',(account_id,)).fetchone():
            raise ValueError('exclusive_hygiene_required')
    enroll_on(c,account_id,at)
    _set_type_on(c,account_id,value,at)
    audit.record_on(c,'operator','commerce.policy',account_id,pool_policy,at)


def release_empty_on(c,at):
    for row in c.execute("SELECT p.account_id FROM commerce_policies p JOIN commerce_inventory i USING(account_id) WHERE p.pool_policy IN ('shared_3','shared_5')").fetchall():
        aid=row['account_id']
        if not occupied_on(c,aid,at) and not tasks_pending_on(c,aid):_set_type_on(c,aid,None,at)


def _candidates(c,tier,pool_policy,at,client_id=None,subject_ref=None,*,evidence=None):
    if pool_policy not in LIMITS or tier not in ('plus','pro'):raise ValueError('invalid_product')
    policies={r['account_id']:r['pool_policy'] for r in c.execute('SELECT * FROM commerce_policies')}
    ids={r[0] for r in c.execute('SELECT account_id FROM commerce_inventory')}
    owners={r['account_id']:(r['client_id'],r['subject_ref']) for r in c.execute('SELECT * FROM commerce_exclusive_owners')}
    result=[]
    commercial=public_pool_policy.commercial_ids_on(c)
    if evidence is None:
        rows=runtime._eligible_on(c,at)
    else:
        rows=c.execute(serviceability.SELECT+" WHERE a.tier=? AND a.purpose='paid'",(tier,))
    for row in rows:
        aid=row['account_id'];current=policies.get(aid)
        if row['tier']!=tier or row['purpose']!='paid' or aid not in ids:continue
        def mark(reason, breakdown=None):
            if evidence is not None:
                evidence[aid]={'reason':reason,'slot':row['slot_id'] or '',
                               'policy':current or '',**(breakdown or {})}
        if commercial is not None and aid not in commercial:
            mark('different_serving_site')
            continue
        if evidence is not None and not serviceability.eligible(row,at=at):
            mark('not_serviceable')
            continue
        breakdown=occupancy_on(c,aid,at)
        occupied=sum(breakdown.values())
        pending=tasks_pending_on(c,aid)
        # A fully empty shared vehicle is logically unassigned even on read-only
        # capacity calls. A write transaction persists release before allocation.
        if current in SHARED and not occupied and not pending:current=None
        if not occupied and pending:
            mark('pending_task',breakdown);continue
        if pool_policy=='exclusive':
            if current!='exclusive' or (aid in owners and owners[aid]!=(client_id,subject_ref)):
                mark('policy_mismatch',breakdown);continue
        elif current not in (None,pool_policy) or aid in owners:
            mark('policy_mismatch',breakdown);continue
        elif current is None and c.execute("SELECT 1 FROM commerce_grants g JOIN pb_leases l ON l.lease_id=g.grant_id WHERE l.account_id=? AND g.pool_policy='exclusive' LIMIT 1",(aid,)).fetchone() and not c.execute('SELECT 1 FROM commerce_hygiene_checks WHERE account_id=?',(aid,)).fetchone():
            mark('hygiene_required',breakdown);continue
        mark('eligible',breakdown)
        result.append(dict(row,allocation_policy=current))
    return result


def capacity_on(c,client_id,tier,pool_policy,at):
    if pool_policy=='exclusive':return {'available_seats':0,'total_seats':0,'unassigned_accounts':0,'capacity_kind':'scenario'}
    rows=_candidates(c,tier,pool_policy,at);limit=LIMITS[pool_policy]
    return {'available_seats':sum(max(0,limit-occupied_on(c,r['account_id'],at)) for r in rows),
        'total_seats':len(rows)*limit,'unassigned_accounts':sum(r['allocation_policy'] is None for r in rows),
        'capacity_kind':'scenario'}


def _choose_on(c,tier,pool_policy,at,client_id,subject_ref,exclude_reservation=None,preferred=None,
               *,evidence=None):
    rows=[]
    occupancy={}
    for row in _candidates(c,tier,pool_policy,at,client_id,subject_ref,evidence=evidence):
        aid=row['account_id']
        counts=occupancy_on(c,aid,at,exclude_reservation=exclude_reservation)
        occupancy[aid]=sum(counts.values())
        if evidence is not None:
            evidence[aid].update(counts)
        if occupancy[aid]<LIMITS[pool_policy]:
            rows.append(row)
        elif evidence is not None:
            evidence[aid]['reason']='full'
    if not rows:
        if evidence is not None:
            raise SelectionSoldOut(evidence)
        raise SoldOut('没有可用席位')
    chosen=next((r for r in rows if r['account_id']==preferred),None)
    if chosen is None:
        chosen=min(rows,key=lambda r:(r['allocation_policy'] is None,
            -occupancy[r['account_id']],r['account_id']))
    if evidence is not None:
        evidence[chosen['account_id']]['reason']='selected'
    _set_type_on(c,chosen['account_id'],pool_policy,at)
    generation=c.execute('SELECT generation FROM commerce_inventory WHERE account_id=?',(chosen['account_id'],)).fetchone()[0]
    return chosen['account_id'],generation


def record_selection_on(c, client, reservation_id, stage, evidence, at):
    # Individual bounded rows retain the exact candidate reason without
    # truncating large fleets or saving the subject/credentials.
    if not evidence:
        audit.record_on(c,client,'commerce.selection.'+stage,reservation_id,'{"reason":"no_candidates"}',at)
    for account_id, decision in sorted(evidence.items()):
        audit.record_on(c,client,'commerce.selection.'+stage,reservation_id,
                        json.dumps({'account':account_id,**decision},separators=(',',':')),at)


def get_reservation_on(c,client_id,reservation_id,at):
    r=c.execute('SELECT * FROM commerce_reservations WHERE reservation_id=? AND client_id=?',(reservation_id,client_id)).fetchone()
    if not r:raise Denied('预约不存在')
    result=dict(r)
    assigned=c.execute('SELECT generation FROM commerce_reservation_assignments WHERE reservation_id=?',(reservation_id,)).fetchone()
    result['assignment_generation']=assigned[0] if assigned else 0
    if result['state']=='reserved' and result['reserved_until']<=at:result['state']='expired'
    return result

def reserve_on(c,*,client_id,subject_ref,tier,pool_policy,duration_seconds,request_key,at):
    require_allowed_on(c,client_id,subject_ref)
    _duration(duration_seconds)
    if pool_policy not in SHARED:raise ValueError('product_retired' if pool_policy=='exclusive' else 'invalid_product')
    if not subject_ref or len(subject_ref)>128:raise ValueError('invalid_subject')
    body=_payload(subject_ref,tier,pool_policy,duration_seconds)
    old=_request(c,client_id,'reserve',request_key,body)
    if old:return get_reservation_on(c,client_id,old['result_id'],at)
    pending=c.execute("SELECT * FROM commerce_reservations WHERE client_id=? AND subject_ref=? AND tier=? AND state='reserved' AND reserved_until>?",(client_id,subject_ref,tier,at)).fetchone()
    if pending:
        if pending['pool_policy']!=pool_policy or pending['duration_seconds']!=duration_seconds:raise ValueError('active_intent_conflict')
        _record(c,client_id,'reserve',request_key,body,pending['reservation_id'])
        return get_reservation_on(c,client_id,pending['reservation_id'],at)
    digest=_subject(client_id,subject_ref)
    existing=c.execute("SELECT l.*,g.retain_until FROM pb_leases l LEFT JOIN commerce_grants g ON g.grant_id=l.lease_id WHERE visitor_hash=? AND tier=? AND ((released_at IS NULL AND expires_at>?) OR (g.retain_until>? AND release_reason IN ('','expired'))) ORDER BY created_at DESC LIMIT 1",(digest,tier,at,at)).fetchone()
    if existing:raise ValueError('active_grant_exists')
    from .public_drain import require_open_on
    require_open_on(c)
    runtime.sweep_on(c,at)
    evidence={}
    account,generation=_choose_on(c,tier,pool_policy,at,client_id,subject_ref,evidence=evidence)
    rid=secrets.token_urlsafe(24)
    c.execute('INSERT INTO commerce_reservations VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (rid,client_id,subject_ref,tier,pool_policy,duration_seconds,account,at+900,'reserved',None,at))
    c.execute('INSERT INTO commerce_reservation_assignments VALUES (?,?)',(rid,generation))
    _record(c,client_id,'reserve',request_key,body,rid)
    record_selection_on(c,client_id,rid,'reserve',evidence,at)
    return get_reservation_on(c,client_id,rid,at)

def grant_on(c,client_id,gid):
    access.get_on(c,client_id,gid)
    r=c.execute('SELECT l.lease_id AS grant_id,l.account_id,l.tier,l.expires_at,l.released_at,g.pool_policy,g.retain_until FROM pb_leases l JOIN commerce_grants g ON g.grant_id=l.lease_id WHERE l.lease_id=?',(gid,)).fetchone()
    if not r:raise Denied('商业授权不存在')
    result=dict(r)
    result['account_alias']='account-'+hashlib.sha256(_payload(client_id,r['account_id']).encode()).hexdigest()[:24]
    return result

def renewal_availability_on(c,client_id,gid,at,exclude_reservation=None):
    """Read-only preflight for a renewal; the transactional renew remains authoritative."""
    g=grant_on(c,client_id,gid)
    limit=LIMITS.get(g['pool_policy'],0)
    occupied=occupied_on(c,g['account_id'],at,exclude_grant=gid,exclude_reservation=exclude_reservation)
    subject=c.execute('SELECT subject_ref FROM access_grants WHERE grant_id=?',(gid,)).fetchone()[0]
    reason=c.execute('SELECT release_reason FROM pb_leases WHERE lease_id=?',(gid,)).fetchone()[0]
    current=c.execute('SELECT pool_policy FROM commerce_policies WHERE account_id=?',(g['account_id'],)).fetchone()
    eligible={r['account_id'] for r in _candidates(c,g['tier'],g['pool_policy'],at,client_id,subject)} if g['pool_policy'] in SHARED else set()
    digest=_subject(client_id,subject)
    other=c.execute("SELECT 1 FROM pb_leases l LEFT JOIN commerce_grants cg ON cg.grant_id=l.lease_id WHERE l.visitor_hash=? AND l.tier=? AND l.lease_id<>? AND ((l.released_at IS NULL AND l.expires_at>?) OR (cg.retain_until>? AND l.release_reason IN ('','expired')))",(digest,g['tier'],gid,at,at)).fetchone()
    released=g['released_at'] is not None or g['retain_until']<=at
    recoverable=bool(g['account_id'] in eligible and occupied < limit and reason in ('','expired') and not other)
    occupied_status=released and reason in ('','expired') and not other and (occupied>=limit or (occupied>0 and current and current[0]!=g['pool_policy']))
    return {'status':'renewable_same_account' if recoverable else ('released_occupied' if occupied_status else 'unavailable'),
            'account_alias':g['account_alias'],'tier':g['tier'],'pool_policy':g['pool_policy'],
            'occupied':occupied,'limit':limit,'released':released,'expires_at':g['expires_at'],
            'same_account_recoverable':recoverable}

def reserve_renewal_on(c,*,client_id,grant_id,duration_seconds,expected_expires_at,request_key,at):
    _duration(duration_seconds)
    body=_payload(grant_id,duration_seconds,expected_expires_at)
    old=_request(c,client_id,'reserve_renewal',request_key,body)
    if old:return get_reservation_on(c,client_id,old['result_id'],at)
    g=grant_on(c,client_id,grant_id)
    subject=c.execute('SELECT subject_ref FROM access_grants WHERE grant_id=?',(grant_id,)).fetchone()[0]
    pending=c.execute("SELECT * FROM commerce_reservations WHERE client_id=? AND subject_ref=? AND tier=? AND state='reserved' AND reserved_until>?",(client_id,subject,g['tier'],at)).fetchone()
    if pending:
        link=c.execute('SELECT * FROM commerce_renewal_reservations WHERE reservation_id=?',(pending['reservation_id'],)).fetchone()
        if not link or link['grant_id']!=grant_id or link['expected_expires_at']!=expected_expires_at or pending['duration_seconds']!=duration_seconds:raise ValueError('active_intent_conflict')
        _record(c,client_id,'reserve_renewal',request_key,body,pending['reservation_id'])
        return get_reservation_on(c,client_id,pending['reservation_id'],at)
    if g['expires_at']!=expected_expires_at:raise ValueError('grant_changed')
    availability=renewal_availability_on(c,client_id,grant_id,at)
    if availability['status']=='released_occupied':raise ValueError('renewal_original_account_occupied')
    if not availability['same_account_recoverable']:raise ValueError('renewal_requires_review')
    from .public_drain import require_open_on
    require_open_on(c)
    _set_type_on(c,g['account_id'],g['pool_policy'],at)
    generation=c.execute('SELECT generation FROM commerce_inventory WHERE account_id=?',(g['account_id'],)).fetchone()[0]
    rid=secrets.token_urlsafe(24)
    c.execute('INSERT INTO commerce_reservations VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (rid,client_id,subject,g['tier'],g['pool_policy'],duration_seconds,g['account_id'],at+900,'reserved',None,at))
    c.execute('INSERT INTO commerce_reservation_assignments VALUES (?,?)',(rid,generation))
    c.execute('INSERT INTO commerce_renewal_reservations VALUES (?,?,?)',(rid,grant_id,expected_expires_at))
    _record(c,client_id,'reserve_renewal',request_key,body,rid)
    audit.record_on(c,client_id,'commerce.reserve_renewal',grant_id,'original account held for 900 seconds',at)
    return get_reservation_on(c,client_id,rid,at)

def activate_on(c,*,client_id,reservation_id,request_key,at):
    r=get_reservation_on(c,client_id,reservation_id,at)
    require_allowed_on(c,client_id,r['subject_ref'])
    body=_payload(reservation_id);old=_request(c,client_id,'activate',request_key,body)
    if old:return json.loads(old['result_json'])
    if r['grant_id']:
        original=c.execute("SELECT result_json FROM commerce_requests WHERE client_id=? AND kind='activate' AND result_id=? LIMIT 1",(client_id,r['grant_id'])).fetchone()
        result=json.loads(original[0]) if original else grant_on(c,client_id,r['grant_id'])
        _record(c,client_id,'activate',request_key,body,result['grant_id'],result);return result
    if r['pool_policy'] not in SHARED:raise ValueError('product_retired')
    if r['state']=='cancelled':raise ValueError('reservation_cancelled')
    renewal=c.execute('SELECT * FROM commerce_renewal_reservations WHERE reservation_id=?',(reservation_id,)).fetchone()
    if renewal:
        result=renew_on(c,client_id=client_id,grant_id=renewal['grant_id'],duration_seconds=r['duration_seconds'],expected_expires_at=renewal['expected_expires_at'],request_key=request_key,at=at,reservation_id=reservation_id)
        _record(c,client_id,'activate',request_key,body,result['grant_id'],result)
        return result
    runtime.sweep_on(c,at)
    # An expired hold is no longer ownership. Recheck original policy and
    # generation and otherwise fulfil only the exact purchased tier/type.
    current_generation=c.execute('SELECT generation FROM commerce_inventory WHERE account_id=?',(r['account_id'],)).fetchone()
    preferred=r['account_id'] if current_generation and current_generation[0]==r['assignment_generation'] else None
    evidence={}
    try:
        account,generation=_choose_on(c,r['tier'],r['pool_policy'],at,client_id,r['subject_ref'],
            exclude_reservation=reservation_id,preferred=preferred,evidence=evidence)
    except SoldOut:
        row=c.execute(serviceability.SELECT+' WHERE a.account_id=?',(r['account_id'],)).fetchone()
        policy=c.execute('SELECT pool_policy FROM commerce_policies WHERE account_id=?',(r['account_id'],)).fetchone()
        if (row is not None and (not policy or policy[0]==r['pool_policy'])
                and row['purpose']=='paid' and row['tier']==r['tier']
                and occupied_on(c,r['account_id'],at,exclude_reservation=reservation_id)<LIMITS[r['pool_policy']]
                and row['last_synced_at'] and at-row['last_synced_at']>=900
                and serviceability.eligible(row,at=row['last_synced_at'])):
            raise ActivationPending('等待运行环境状态更新')
        raise
    c.execute('UPDATE commerce_reservations SET account_id=? WHERE reservation_id=?',(account,reservation_id))
    c.execute('INSERT INTO commerce_reservation_assignments VALUES (?,?) ON CONFLICT(reservation_id) DO UPDATE SET generation=excluded.generation',(reservation_id,generation))
    r=dict(r,account_id=account,assignment_generation=generation)
    digest=_subject(client_id,r['subject_ref']);gid=secrets.token_urlsafe(24)
    if c.execute("SELECT 1 FROM pb_leases l LEFT JOIN commerce_grants g ON g.grant_id=l.lease_id WHERE visitor_hash=? AND tier=? AND ((released_at IS NULL AND expires_at>?) OR (g.retain_until>? AND release_reason IN ('','expired')))",(digest,r['tier'],at,at)).fetchone():raise ValueError('active_grant_exists')
    c.execute('INSERT OR IGNORE INTO pb_visitors VALUES (?,?)',(digest,at))
    c.execute('INSERT INTO pb_owners(visitor_hash,account_id) VALUES (?,?) ON CONFLICT DO NOTHING',(digest,r['account_id']))
    owner=c.execute('SELECT id FROM pb_owners WHERE visitor_hash=? AND account_id=?',(digest,r['account_id'])).fetchone()[0]
    expiry=at+r['duration_seconds']
    c.execute('INSERT INTO pb_leases(lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at,expires_at) VALUES (?,?,?,?,?,?,?,?)',(gid,owner,digest,r['account_id'],r['tier'],at,at,expiry))
    c.execute('INSERT INTO access_grants VALUES (?,?,?,?,?)',(gid,client_id,r['subject_ref'],'commerce:'+reservation_id,body))
    if r['pool_policy']=='exclusive':
        c.execute('INSERT INTO commerce_exclusive_owners VALUES (?,?,?,?) ON CONFLICT(account_id) DO NOTHING',(r['account_id'],client_id,r['subject_ref'],at))
        c.execute('DELETE FROM commerce_hygiene_checks WHERE account_id=?',(r['account_id'],))
    c.execute('INSERT INTO commerce_grants VALUES (?,?,?)',(gid,r['pool_policy'],expiry+RETENTION[r['duration_seconds']]))
    c.execute("UPDATE commerce_reservations SET state='activated',grant_id=? WHERE reservation_id=?",(gid,reservation_id))
    result=grant_on(c,client_id,gid);_record(c,client_id,'activate',request_key,body,gid,result)
    release_empty_on(c,at)
    audit.record_on(c,client_id,'commerce.activate',gid,'grant activated',at)
    record_selection_on(c,client_id,reservation_id,'activate',evidence,at)
    queue_audit(c,actor='client:'+client_id,action='seat.assigned',object_type='grant',object_id=gid,
                detail={'account_id':r['account_id'],'seat':f'pb-{owner}','tier':r['tier'],'pool_policy':r['pool_policy'],
                        'subject_ref':r['subject_ref'],'reservation_id':reservation_id,'expires_at':expiry},at=at)
    return result

def cancel_on(c,client_id,reservation_id,at):
    r=get_reservation_on(c,client_id,reservation_id,at)
    if not r['grant_id']:c.execute("UPDATE commerce_reservations SET state='cancelled' WHERE reservation_id=?",(reservation_id,))
    release_empty_on(c,at)
    return get_reservation_on(c,client_id,reservation_id,at)

def renew_on(c,*,client_id,grant_id,duration_seconds,expected_expires_at,request_key,at,reservation_id=None):
    retention=_duration(duration_seconds);body=_payload(grant_id,duration_seconds,expected_expires_at)
    old=_request(c,client_id,'renew',request_key,body)
    if old:return json.loads(old['result_json'])
    # A site-only rollback may reconcile a new order through the legacy renew
    # route. Resolve only the exact persisted reserve key and payload.
    if reservation_id is None and request_key.startswith('activate:'):
        held=c.execute("SELECT result_id,body FROM commerce_requests WHERE client_id=? AND kind='reserve_renewal' AND request_key=?",(client_id,'reserve:'+request_key[len('activate:'):])).fetchone()
        if held:
            if held['body']!=body:raise ValueError('idempotency_conflict')
            reservation=get_reservation_on(c,client_id,held['result_id'],at)
            if reservation['state']=='cancelled':raise ValueError('reservation_cancelled')
            reservation_id=reservation['reservation_id']
    g=grant_on(c,client_id,grant_id)
    if g['pool_policy'] not in SHARED:raise ValueError('product_retired')
    reason=c.execute('SELECT release_reason FROM pb_leases WHERE lease_id=?',(grant_id,)).fetchone()[0]
    if reason not in ('','expired'):raise Denied('已撤销授权不可续期')
    if g['expires_at']!=expected_expires_at:raise ValueError('grant_changed')
    subject=c.execute('SELECT subject_ref FROM access_grants WHERE grant_id=?',(grant_id,)).fetchone()[0]
    digest=_subject(client_id,subject)
    if c.execute("SELECT 1 FROM pb_leases l LEFT JOIN commerce_grants cg ON cg.grant_id=l.lease_id WHERE l.visitor_hash=? AND l.tier=? AND l.lease_id<>? AND ((l.released_at IS NULL AND l.expires_at>?) OR (cg.retain_until>? AND l.release_reason IN ('','expired')))",(digest,g['tier'],grant_id,at,at)).fetchone():raise ValueError('active_grant_exists')
    if not renewal_availability_on(c,client_id,grant_id,at,exclude_reservation=reservation_id)['same_account_recoverable']:raise SoldOut('原席位已不可用')
    _set_type_on(c,g['account_id'],g['pool_policy'],at)
    expires=max(at,g['expires_at'])+duration_seconds
    c.execute("UPDATE pb_leases SET expires_at=?,released_at=NULL,release_reason='' WHERE lease_id=?",(expires,grant_id))
    c.execute('UPDATE commerce_grants SET retain_until=? WHERE grant_id=?',(expires+retention,grant_id))
    if reservation_id:
        c.execute("UPDATE commerce_reservations SET state='activated',grant_id=? WHERE reservation_id=?",(grant_id,reservation_id))
    result=grant_on(c,client_id,grant_id);_record(c,client_id,'renew',request_key,body,grant_id,result)
    audit.record_on(c,client_id,'commerce.renew',grant_id,'grant renewed',at)
    queue_audit(c,actor='client:'+client_id,action='entitlement.renewed',object_type='grant',object_id=grant_id,
                detail={'duration_seconds':duration_seconds,'expected_expires_at':expected_expires_at},at=at)
    return result

def compensate_on(c,*,client_id,grant_id,seconds,expected_expires_at,request_key,operator,reason,at,max_ttl=None):
    """Extend the original grant once; never move its account or change its pool."""
    if type(seconds) is not int or not 0<seconds<=2592000:raise ValueError('invalid_compensation_seconds')
    if not operator.strip() or len(operator)>128 or not reason.strip() or len(reason)>500:raise ValueError('audit_reason_required')
    body=_payload(grant_id,seconds,expected_expires_at,operator,reason)
    old=_request(c,client_id,'compensate',request_key,body)
    if old:return json.loads(old['result_json'])
    g=grant_on(c,client_id,grant_id)
    release=c.execute('SELECT release_reason FROM pb_leases WHERE lease_id=?',(grant_id,)).fetchone()[0]
    if release not in ('','expired'):raise Denied('已撤销授权不可补时')
    if g['expires_at']!=expected_expires_at:raise ValueError('grant_changed')
    expires=max(at,g['expires_at'])+seconds
    if max_ttl is not None and expires>at+max_ttl:raise Denied('授权期限超过接入方上限')
    # An active/retained seat already owns inventory, even when its account needs repair.
    if g['expires_at']<=at or g['released_at'] is not None:
        subject=c.execute('SELECT subject_ref FROM access_grants WHERE grant_id=?',(grant_id,)).fetchone()[0]
        digest=_subject(client_id,subject)
        if c.execute("SELECT 1 FROM pb_leases l LEFT JOIN commerce_grants cg ON cg.grant_id=l.lease_id WHERE l.visitor_hash=? AND l.tier=? AND l.lease_id<>? AND ((l.released_at IS NULL AND l.expires_at>?) OR (cg.retain_until>? AND l.release_reason IN ('','expired')))",(digest,g['tier'],grant_id,at,at)).fetchone():raise ValueError('active_grant_exists')
        current=c.execute('SELECT pool_policy FROM commerce_policies WHERE account_id=?',(g['account_id'],)).fetchone()
        if not current or current[0]!=g['pool_policy']:raise SoldOut('原席位已不可用')
        eligible={r['account_id'] for r in _candidates(c,g['tier'],g['pool_policy'],at,client_id,subject)}
        if g['account_id'] not in eligible or occupied_on(c,g['account_id'],at,exclude_grant=grant_id)>=LIMITS[g['pool_policy']]:raise SoldOut('原席位已不可用')
    retention=max(0,g['retain_until']-g['expires_at'])
    c.execute("UPDATE pb_leases SET expires_at=?,released_at=NULL,release_reason='' WHERE lease_id=?",(expires,grant_id))
    c.execute('UPDATE commerce_grants SET retain_until=? WHERE grant_id=?',(expires+retention,grant_id))
    result=grant_on(c,client_id,grant_id)
    _record(c,client_id,'compensate',request_key,body,grant_id,result)
    audit.record_on(c,client_id+':'+operator,'commerce.compensate',grant_id,reason,at)
    return result

def confirm_hygiene_on(c,account_id,operator,reason,at):
    """Attest external cleanup, never delete tenant content automatically."""
    if not operator.strip() or len(reason.strip())<12:raise ValueError('hygiene_reason_required')
    if not c.execute('SELECT 1 FROM accounts WHERE account_id=?',(account_id,)).fetchone():raise Denied('账号不存在')
    if occupied_on(c,account_id,at):raise ValueError('account_occupied')
    if c.execute("SELECT 1 FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE l.account_id=? AND t.state='running'",(account_id,)).fetchone():raise ValueError('tasks_running')
    c.execute('DELETE FROM commerce_exclusive_owners WHERE account_id=?',(account_id,))
    c.execute('INSERT INTO commerce_hygiene_checks VALUES (?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET operator=excluded.operator,reason=excluded.reason,checked_at=excluded.checked_at',(account_id,operator,reason,at))
    audit.record_on(c,operator,'commerce.hygiene',account_id,reason,at)

if __name__=='__main__':
    import argparse

    from .clock import now
    from .db import Db
    parser=argparse.ArgumentParser(description='Confirm verified exclusive account cleanup; does not erase data')
    parser.add_argument('--database',required=True)
    parser.add_argument('--account',required=True)
    parser.add_argument('--operator',required=True)
    parser.add_argument('--reason',required=True)
    parser.add_argument('--confirm-no-tenant-data',action='store_true',required=True)
    args=parser.parse_args()
    db=Db(args.database)
    try:
        db.migrate()
        db.write_now(lambda c:confirm_hygiene_on(c,args.account,args.operator,args.reason,now()))
        print('Hygiene attestation recorded; no account content or credentials were modified.')
    finally:db.close()
