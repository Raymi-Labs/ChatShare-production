"""Read-only upstream discovery; observations are independent of account health."""
import asyncio
from contextlib import closing
import json
import os
import sqlite3
import time

from utils import store, feature_quotas as ledger

LABELS={'deep_research':'深度研究','image_gen':'生图','file_upload':'文件上传',
        'paste_text_to_file':'长文本转文件','reason':'手动深度思考'}
_pending={}


def resource_group(c,account_id):
    """Use the inventory's account identity, never one balance per credential."""
    import hashlib
    columns=('account_id','token','real_email','refresh_info')
    rows=[dict(zip(columns,r)) for r in c.execute('SELECT '+','.join(columns)+' FROM accounts')]
    target=next((r for r in rows if r['account_id']==account_id),None)
    if target is None:raise ValueError('Quota account unavailable')
    identity=store.account_identity_key(target)
    key='resource_'+hashlib.sha256(identity.encode()).hexdigest()
    accounts=[r['account_id'] for r in rows if store.account_identity_key(r)==identity]
    aliases={r[0] for r in c.execute('SELECT DISTINCT resource_id FROM feature_quota_resource_aliases WHERE credential_id IN ('+','.join('?' for _ in accounts)+')',accounts)}
    if len(aliases)>1:
        raise ledger.QuotaDenied('quota_identity_merge_requires_reconciliation')
    return next(iter(aliases)) if aliases else key,accounts


def resource_key(account_id):
    with closing(store._connect()) as c:
        return resource_group(c,account_id)[0]


def ingest(account_id,payload,*,now=None):
    now=time.time() if now is None else now
    rows=ledger.parse_observations(payload)
    if not rows:return False
    with store._WRITE_LOCK,closing(store._connect()) as c:
        c.execute('BEGIN IMMEDIATE')
        resource,accounts=resource_group(c,account_id)
        c.executemany('INSERT OR IGNORE INTO feature_quota_resource_aliases VALUES(?,?)',[(aid,resource) for aid in accounts])
        for feature,remaining,reset in rows:
            if reset>now:
                ledger.observe(c,resource,feature,remaining,reset,now=now)
                ledger.reconcile_external(c,resource,feature,now=now)
        c.commit()
    return True


def account_view(account_id,*,now=None):
    now=time.time() if now is None else now
    with closing(store._connect()) as c:
        resource,_=resource_group(c,account_id)
        rows=c.execute('SELECT feature,remaining,reset_at,observed_at FROM feature_quota_snapshots '
                       'WHERE account_id=? ORDER BY feature',(resource,)).fetchall()
    return [dict(feature=f,label=LABELS[f],measurement='verified_count' if f=='deep_research' else 'observed',remaining=r,reset_at=reset,observed_at=stamp,
                 status='measured' if now-stamp<=900 and now<reset else 'stale')
            for f,r,reset,stamp in rows]


async def _fetch(account_id):
    from chatgpt.authorization import verify_token
    from chatgpt.fp import get_fp,extract_header_fp
    from gateway.frontend_sync import current_frontend_request,refresh_cached_frontend,get_session_cookie
    from utils.Client import Client
    from utils.configs import pick_chatgpt_base_url
    with closing(store._connect()) as c:
        row=c.execute('SELECT token FROM accounts WHERE account_id=?',(account_id,)).fetchone()
    if not row:raise ValueError('Quota account unavailable')
    token=row[0];started=store.get_account_snapshot(token=token)
    access=await verify_token(token)
    token,access=current_frontend_request(started,token,access)
    context=await refresh_cached_frontend(token,access or '',get_fp(token).copy())
    if context:access=context['session']['accessToken']
    token,access=current_frontend_request(started,token,access)
    if not access:raise ValueError('Quota authentication unavailable')
    if context and context.get('stable_account_id')!=account_id:
        raise ValueError('Quota account changed')
    fp=context['fingerprint'].copy() if context else get_fp(token).copy()
    cookies=dict(context['cookies']) if context else get_session_cookie(token,access)
    client=Client(proxy=fp.pop('proxy_url',None),impersonate=fp.pop('impersonate','safari15_3'),timeout=20)
    try:
        headers=extract_header_fp(fp)
        headers.update({'authorization':'Bearer '+access,'origin':'https://chatgpt.com','referer':'https://chatgpt.com/'})
        response=await client.post(pick_chatgpt_base_url().rstrip('/')+'/backend-api/conversation/init',
            headers=headers,cookies=cookies,json={'gizmo_id':None,'requested_default_model':'auto',
                'conversation_id':None,'timezone':'Asia/Shanghai','timezone_offset_min':-480},stream=True)
        if response.status_code!=200:raise ValueError('Quota upstream status '+str(response.status_code))
        payload=json.loads(await response.atext())
        if not ingest(account_id,payload):raise ValueError('Quota fields unavailable')
        return account_view(account_id)
    finally:
        await client.close()


async def sync(account_id,*,max_age=300):
    rows=account_view(account_id)
    if any(r['feature']=='deep_research' for r in rows) and all(time.time()-r['observed_at']<max_age and r['status']=='measured' for r in rows):return rows
    key=(asyncio.get_running_loop(),resource_key(account_id))
    task=_pending.get(key)
    if task is None:
        task=asyncio.create_task(_bounded_fetch(account_id))
        _pending[key]=task
        def completed(done):
            _pending.pop(key,None)
            if not done.cancelled():done.exception()  # Observe errors even if all waiters disconnected.
        task.add_done_callback(completed)
    return await asyncio.shield(task)


def assign_formal_slots(c,account_id,now):
    """Current retained Seats determine identities; slot balances outlive tenants."""
    from utils import seat_store,catalog_store
    resource,accounts=resource_group(c,account_id)
    rows=c.execute('SELECT s.entitlement_id,a.email,e.tier FROM entitlement_seats s '
                   'JOIN user_entitlements e ON e.entitlement_id=s.entitlement_id '
                   'JOIN user_auth a ON a.user_id=e.user_id WHERE s.account_id IN ('+','.join('?' for _ in accounts)+') ORDER BY s.entitlement_id',
                   accounts).fetchall()
    active=[];capacities=set()
    for eid,email,tier in rows:
        seat=seat_store.get(c,eid)
        if not seat_store.retained(c,seat,email,tier,now):continue
        terms=catalog_store.order_terms(c,seat.source_order_id)
        if not terms or not terms.get('seat_count'):raise ledger.QuotaDenied('quota_vehicle_unknown')
        capacities.add(terms['seat_count']);active.append(eid)
    if not active:return None
    if len(capacities)!=1:raise ledger.QuotaDenied('quota_vehicle_size_changed')
    capacity=next(iter(capacities))
    if len(active)>capacity:raise ledger.QuotaDenied('quota_vehicle_overoccupied')
    for (owner,) in c.execute('SELECT owner FROM feature_quota_slots WHERE account_id=? AND owner IS NOT NULL',
                             (resource,)).fetchall():
        if owner not in active:ledger.release_slot(c,resource,owner,now=now)
    for eid in active:ledger.bind_slot(c,resource,eid,capacity,now=now)
    return capacity


def allocate_formal(account_id,*,now=None):
    now=time.time() if now is None else now
    with store._WRITE_LOCK,closing(store._connect()) as c:
        c.execute('BEGIN IMMEDIATE')
        n=assign_formal_slots(c,account_id,now)
        resource,_=resource_group(c,account_id)
        if n is not None:ledger.allocate(c,resource,'deep_research',n,now=now)
        c.commit()


def entitlement_view(user_id,eid,*,now=None):
    now=time.time() if now is None else now
    with closing(store._connect()) as c:
        row=c.execute('SELECT s.account_id FROM user_entitlements e '
                      'JOIN entitlement_seats s ON s.entitlement_id=e.entitlement_id '
                      'WHERE e.user_id=? AND e.entitlement_id=? AND s.released=0',(user_id,eid)).fetchone()
        if not row:return {'status':'unknown','available':None}
        resource,_=resource_group(c,row[0])
        slot=c.execute('SELECT slot FROM feature_quota_slots WHERE account_id=? AND owner=?',(resource,eid)).fetchone()
        if not slot:return {'status':'unknown','available':None}
        result=ledger.balance(c,resource,'deep_research',slot[0],now=now)
        if result.get('observed_at') and now-result['observed_at']>900:result['status']='stale'
        return result


async def admit_research(context,body):
    """Reserve before any research-generating network call; replay never resends."""
    import hashlib
    from fastapi import HTTPException
    if context is None or context.is_trial or context.is_test or context.is_promotion or context.is_free or getattr(context,'is_welfare_continuation',False):return None
    messages=body.get('messages')
    mid=messages[-1].get('id') if isinstance(messages,list) and messages and isinstance(messages[-1],dict) else None
    if not isinstance(mid,str) or not mid or len(mid)>256:
        raise HTTPException(400,'研究请求缺少稳定消息标识，请重新进入会话')
    rid='quota_'+hashlib.sha256((context.user_id+':'+context.entitlement_id+':'+mid).encode()).hexdigest()
    try:
        await sync(context.account_id,max_age=30)
        now=time.time()
        with store._WRITE_LOCK,closing(store._connect()) as c:
            c.execute('BEGIN IMMEDIATE')
            if c.execute('SELECT 1 FROM feature_quota_reservations WHERE request_id=?',(rid,)).fetchone():
                raise HTTPException(409,'研究已提交，请打开原会话查看进度，勿重复发送')
            n=assign_formal_slots(c,context.account_id,now)
            if n is None:raise ledger.QuotaDenied('quota_no_formal_seat')
            resource,_=resource_group(c,context.account_id)
            ledger.allocate(c,resource,'deep_research',n,now=now)
            slot=c.execute('SELECT slot FROM feature_quota_slots WHERE account_id=? AND owner=?',
                           (resource,context.entitlement_id)).fetchone()
            if not slot:raise ledger.QuotaDenied('quota_no_formal_seat')
            ledger.reserve(c,rid,resource,'deep_research',slot[0],context.entitlement_id,now=now)
            c.execute('INSERT INTO feature_quota_request_owners VALUES(?,?)',(rid,os.getpid()))
            c.commit()
        return rid
    except ledger.QuotaDenied as exc:
        status=429 if str(exc) in ('quota_share_exhausted','quota_upstream_exhausted') else 503
        raise HTTPException(status,'深度研究额度已用尽，请等待恢复；普通聊天仍可使用' if status==429
                            else '深度研究额度正在同步，请稍后重试；普通聊天仍可使用') from None
    except (ValueError,TimeoutError,sqlite3.Error,store.StoreError):
        raise HTTPException(503,'深度研究额度暂时无法同步；普通聊天仍可使用') from None


def settle_usage(request_id,state):
    """No-op for older or non-quota usage; caller supplies trusted task evidence."""
    with store._WRITE_LOCK,closing(store._connect()) as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT owner,state FROM feature_quota_reservations WHERE request_id=?',(request_id,)).fetchone()
        if row and row[1] not in ('consumed','released'):
            ledger.settle(c,request_id,row[0],state,now=time.time())
        c.commit()


def project_init(context,payload):
    """Project only the research balance; never rewrite model or tool capability."""
    if context.is_trial or context.is_test or context.is_promotion or context.is_free:return payload
    if not isinstance(payload,dict) or not isinstance(payload.get('limits_progress'),list):return payload
    try:
        allocate_formal(context.account_id)
        view=entitlement_view(context.user_id,context.entitlement_id)
    except (ValueError,sqlite3.Error,store.StoreError):
        view={'available':None}
    items=[]
    for item in payload['limits_progress']:
        if isinstance(item,dict) and item.get('feature_name')=='deep_research':
            if view.get('available') is not None and view.get('status')=='measured':items.append({**item,'remaining':view['available']})
        else:items.append(item)
    return {**payload,'limits_progress':items}


def record_submission(request_id):
    """Persist before sending. A crash thereafter is uncertain, never a refund."""
    with store._WRITE_LOCK,closing(store._connect()) as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT state FROM feature_quota_reservations WHERE request_id=?',(request_id,)).fetchone()
        if not row or row[0]!='reserved':raise store.StoreError('Quota reservation unavailable')
        c.execute('INSERT INTO feature_quota_submissions VALUES(?,?)',(request_id,time.time()))
        c.commit()


def allocation_view(account_id, *, now=None):
    now=time.time() if now is None else now
    with closing(store._connect()) as c:
        resource,_=resource_group(c,account_id)
        snap=c.execute('SELECT cycle FROM feature_quota_snapshots WHERE account_id=? AND feature=?',
                       (resource,'deep_research')).fetchone()
        if not snap:return {'slots':[],'external_debit':0,'pending':0}
        slots=[{'number':slot+1,**ledger.balance(c,resource,'deep_research',slot,now=now)}
               for (slot,) in c.execute('SELECT slot FROM feature_quota_shares WHERE account_id=? AND feature=? AND cycle=? ORDER BY slot',
                                       (resource,'deep_research',snap[0])).fetchall()]
        debit=c.execute('SELECT COALESCE(SUM(amount),0) FROM feature_quota_adjustments WHERE account_id=? AND feature=? AND cycle=?',
                        (resource,'deep_research',snap[0])).fetchone()[0]
        pending=c.execute("SELECT COUNT(*) FROM feature_quota_reservations WHERE account_id=? AND state IN ('reserved','accepted','reconciling')",
                          (resource,)).fetchone()[0]
        return {'slots':slots,'external_debit':debit,'pending':pending}


async def run_once():
    """Bounded background refresh of allocated resources, never all credentials."""
    from utils.Logger import logger
    recover_dead_requests()
    with closing(store._connect()) as c:
        accounts=c.execute('SELECT DISTINCT s.account_id FROM entitlement_seats s WHERE s.released=0').fetchall()
    deadline=time.monotonic()+45
    seen=set()
    for (account,) in accounts:
        if time.monotonic()>=deadline:break
        try:
            resource=resource_key(account)
            if resource in seen:continue
            seen.add(resource)
            await asyncio.wait_for(sync(account,max_age=600),max(.01,deadline-time.monotonic()))
            allocate_formal(account)
        except (ValueError,TimeoutError,sqlite3.Error,store.StoreError) as exc:
            logger.warning(f'[quota] refresh unavailable kind={type(exc).__name__}')


def inventory_states(*, now=None):
    """One local read, no upstream I/O in the inventory list."""
    import hashlib
    now=time.time() if now is None else now
    with closing(store._connect()) as c:
        snapshots={r[0]:r[1:] for r in c.execute("SELECT account_id,remaining,reset_at,observed_at FROM feature_quota_snapshots WHERE feature='deep_research'")}
        result={}
        aliases=dict(c.execute('SELECT credential_id,resource_id FROM feature_quota_resource_aliases'))
        for aid,token,email,info in c.execute('SELECT account_id,token,real_email,refresh_info FROM accounts'):
            identity=store.account_identity_key(dict(token=token,real_email=email,refresh_info=info))
            value=snapshots.get(aliases.get(aid,'resource_'+hashlib.sha256(identity.encode()).hexdigest()))
            result[aid]='unknown' if value is None else ('stale' if now-value[2]>900 or now>=value[1] else 'available' if value[0]>0 else 'exhausted')
        return result


async def _bounded_fetch(account_id):
    try:
        return await asyncio.wait_for(_fetch(account_id),40)
    except Exception as exc:
        raise ValueError('Quota sync unavailable: '+type(exc).__name__) from None


def recover_dead_requests():
    """Use the existing single-host PID liveness rule, never a refund TTL."""
    with store._WRITE_LOCK,closing(store._connect()) as c:
        c.execute('BEGIN IMMEDIATE')
        rows=c.execute("SELECT r.request_id,r.owner,p.pid,s.submitted_at FROM feature_quota_reservations r "
                       "JOIN feature_quota_request_owners p ON p.request_id=r.request_id "
                       "LEFT JOIN feature_quota_submissions s ON s.request_id=r.request_id WHERE r.state='reserved'").fetchall()
        for rid,owner,pid,submitted in rows:
            try:
                os.kill(pid,0)
            except ProcessLookupError:
                ledger.settle(c,rid,owner,'released' if submitted is None else 'reconciling',now=time.time())
            except PermissionError:
                pass
        c.commit()


def purchase_preview(email,plan,*,now=None):
    """Local cached range only. Never hold inventory or delay payment for a probe."""
    from utils import seed_lifecycle
    now=time.time() if now is None else now
    values=[];stamps=[];unknown=0
    with closing(store._connect()) as c:
        auth=c.execute('SELECT seed FROM user_auth WHERE email=?',(email,)).fetchone()
        if not auth:return {'available':False}
        n=plan['seat_count']
        candidates=seed_lifecycle.allocation_candidates(c,plan['tier'],plan['density'],n,auth[0],now)
        for _,aid in candidates:
            resource,_=resource_group(c,aid)
            snap=c.execute("SELECT cycle,remaining,reset_at,observed_at FROM feature_quota_snapshots WHERE account_id=? AND feature='deep_research'",(resource,)).fetchone()
            if not snap or now-snap[3]>900 or now>=snap[2]:unknown+=1;continue
            shares=c.execute("SELECT slot FROM feature_quota_shares WHERE account_id=? AND feature='deep_research' AND cycle=?",(resource,snap[0])).fetchall()
            occupied={r[0] for r in c.execute('SELECT slot FROM feature_quota_slots WHERE account_id=? AND owner IS NOT NULL',(resource,))}
            if shares:
                for (slot,) in shares:
                    if slot not in occupied:values.append(ledger.balance(c,resource,'deep_research',slot,now=now)['available'])
            else:
                pending=c.execute("SELECT COUNT(*) FROM feature_quota_reservations WHERE account_id=? AND state IN ('reserved','accepted','reconciling')",(resource,)).fetchone()[0]
                total=max(0,snap[1]-pending)
                values.extend([total//n,(total+n-1)//n])
            stamps.append(snap[3])
    return {'available':bool(values),'minimum':min(values) if values else None,'maximum':max(values) if values else None,
            'observed_at':min(stamps) if stamps else None,'unknown_accounts':unknown}
