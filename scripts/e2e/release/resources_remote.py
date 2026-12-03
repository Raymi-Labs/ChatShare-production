"""Invoked over SSH stdin by resources.py; never installed as a public endpoint."""
import hashlib
import json
import secrets
import time
from utils import store, entitlement_store, catalog_store, audit, trials


def main(request):
    now = int(time.time())
    action = request['action']
    actors = request.get('actors', [])
    for actor in actors:
        if not actor['email'].endswith('@acceptance.chatshare.test') or not actor['email'].startswith('qa-'):
            raise ValueError('Only reserved acceptance identities may be changed')
    if action in ('grant','cleanup'):
        import re
        if not re.fullmatch(r'[a-zA-Z0-9-]{1,35}',request.get('run','')):raise ValueError('Invalid run')
    if action == 'create':
        for actor in actors:
            existing = store.get_user_auth(actor['email'])
            if existing:
                # Never reset passwords, trial windows or existing user state.
                continue
            salt = secrets.token_bytes(16)
            digest = hashlib.pbkdf2_hmac('sha256', actor['password'].encode(), salt, 100000)
            password_hash = f'pbkdf2_sha256$100000${salt.hex()}${digest.hex()}'
            store.create_user_with_trial(actor['email'], password_hash=password_hash,
                seed=secrets.token_hex(24), status='active', trial_tier='plus',
                trial_total=trials.SIGNUP_TRIAL_COUNT, trial_seconds=3600)
            audit.record('acceptance.user_created', actor='release-acceptance',
                         subject=audit.subject_id(actor['email']), detail={'source':'operator'})
    elif action == 'grant':
        # Zero-money operator grants use normal order -> entitlement -> capacity.
        # No provider receipt is fabricated; these never prove payment handling.
        tier, density = request['tier'], request['density']
        if tier not in ('plus','pro') or density not in ('shared','solo'):
            raise ValueError('Invalid grant')
        offers = [p for p in catalog_store.all_rows() if p['listed'] and p['tier']==tier
                  and p['density']==density]
        if not offers:
            raise ValueError('No listed offer for this tier/density')
        plan = min(offers, key=lambda p: (p['days'], -p['seat_count']))
        for actor in actors:
            if actor['label']=='C' and density=='shared':
                from utils import admin_entitlement_ops
                existing=next((e for e in admin_entitlement_ops.lookup(actor['email'])['entitlements'] if e['tier']==tier and e['status']=='active'),None)
                if existing:
                    source=store.get_order(existing['source_order_id'])
                    if source['payment_method']!='acceptance-grant' or source['amount_minor']!=0:
                        raise ValueError('Baseline actor has non-test payment; inspect manually')
                    if existing['expires_at'] < now+7*86400:
                        command={'action':'compensate','entitlement_id':existing['entitlement_id'],'order_id':existing['source_order_id'],
                            'expected_version':existing['version'],'reason':'Retain two minimal paid history baselines',
                            'operation_id':'qa-baseline-'+tier+'-'+str(existing['expires_at']),
                            'extra_seconds':30*86400-max(0,existing['expires_at']-now)}
                        admin_entitlement_ops.preview(command)
                        admin_entitlement_ops.commit({**command,'confirmed':True},actor='release-acceptance')
                    continue
            oid='qa-'+hashlib.sha256((request['run']+actor['email']+tier+density).encode()).hexdigest()[:32]
            old=store.get_order(oid)
            if old and (old['email']!=actor['email'] or old['payment_method']!='acceptance-grant'):
                raise ValueError('Order ownership mismatch')
            if not old:
                store.create_order(oid,actor['email'],plan['id'],'0.00',
                    payment_provider='operator',payment_method='acceptance-grant',currency='CNY',if_absent=True)
                # Explicit administrative award, not proof of a real payment.
                if not store.activate_order(oid,now+(30*86400 if actor['label']=='C' and density=='shared' else 4*3600)):
                    raise ValueError('Could not activate test award')
                audit.record('acceptance.entitlement_granted', actor='release-acceptance',
                    subject=audit.subject_id(actor['email']), detail={'order_id':oid,'source':'operator','reason':'bounded_zero_money_test_award'})
            entitlement_store.sync_user_entitlements(actor['email'])
            for item in entitlement_store.list_user_entitlements(actor['email'])['entitlements']:
                if item['tier']==tier:
                    entitlement_store.activate_entitlement(actor['email'],item['entitlement_id'])
        if density == 'shared' and len(actors) == 2:
            from utils import admin_entitlement_ops
            states=[next(e for e in admin_entitlement_ops.lookup(a['email'])['entitlements'] if e['tier']==tier) for a in actors]
            first,second=states
            if first['status']!='active' or second['status']!='active':
                raise ValueError('Real seat capacity unavailable')
            if first['account_id']!=second['account_id']:
                uid=store.get_user_auth(actors[1]['email'])['user_id']
                owner='chat:'+hashlib.sha256((uid+':'+second['entitlement_id']).encode()).hexdigest()
                with store._connect() as conn:
                    if conn.execute('SELECT 1 FROM conversations WHERE seed=? AND account!=? LIMIT 1',(owner,first['account_id'])).fetchone():
                        raise ValueError('Refuse to move actor with existing conversation history')
                command={'action':'switch','entitlement_id':second['entitlement_id'],
                    'order_id':second['source_order_id'],'expected_version':second['version'],
                    'reason':'Prepare same-upstream acceptance pair before conversations',
                    'operation_id':'qa-align-'+request['run']+'-'+tier,
                    'account_id':first['account_id']}
                admin_entitlement_ops.preview(command)
                admin_entitlement_ops.commit({**command,'confirmed':True},actor='release-acceptance')
    elif action == 'cleanup':
        # Revoke only zero-money awards named by this exact run. Keep financial
        # rows and conversations; do not use refund semantics for a free award.
        from utils import seat_store
        for actor in actors:
            if actor['label']=='C' and actor['email']=='qa-c@acceptance.chatshare.test':
                continue # Explicitly retained one-seat-per-tier historical baseline.
            with store._WRITE_LOCK, store._connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                for tier in ([request['tier']] if request.get('tier') else ('plus','pro')):
                    for density in ('shared','solo'):
                        oid='qa-'+hashlib.sha256((request['run']+actor['email']+tier+density).encode()).hexdigest()[:32]
                        order=conn.execute('SELECT email,payment_method,amount_minor FROM orders WHERE order_id=?',(oid,)).fetchone()
                        if not order: continue
                        if tuple(order)!=(actor['email'],'acceptance-grant',0):
                            raise ValueError('Refuse cleanup of non-test order')
                        conn.execute('UPDATE entitlement_orders SET invalidated=1 WHERE order_id=?',(oid,))
                        conn.execute('UPDATE entitlement_seats SET released=1,generation=generation+1 WHERE source_order_id=? AND released=0',(oid,))
                conn.commit()
            audit.record('acceptance.awards_revoked',actor='release-acceptance',subject=audit.subject_id(actor['email']),detail={'source':'operator','reason':request['run']})
    elif action not in ('inspect','logs'):
        raise ValueError('Unknown resource operation')
    output={'actors':[],'at':now}
    with store._connect() as conn:
        for actor in actors:
            row=conn.execute('SELECT user_id,status FROM user_auth WHERE email=?',(actor['email'],)).fetchone()
            if not row:
                output['actors'].append({'label':actor['label'],'exists':False});continue
            item={'label':actor['label'],'exists':True,'user_id':row[0],'status':row[1],
                  'entitlements':entitlement_store.list_user_entitlements(actor['email'])['entitlements']}
            item['seats']=[dict(zip(('entitlement_id','account_id','density','released'),r)) for r in conn.execute(
                'SELECT s.entitlement_id,s.account_id,s.density,s.released FROM entitlement_seats s JOIN user_entitlements e ON e.entitlement_id=s.entitlement_id WHERE e.user_id=?',(row[0],))]
            item['mounts'] = {}
            uid=row[0]
            latest=conn.execute('SELECT entitlement_id,account_id FROM chat_sessions WHERE user_id=? ORDER BY created_at DESC',(uid,)).fetchall()
            for eid,aid in latest:
                item['mounts'].setdefault(eid,aid)
            item['trial']=dict(zip(('started_at','expires_at'),conn.execute('SELECT started_at,expires_at FROM trial_windows WHERE email=?',(actor['email'],)).fetchone() or (None,None)))
            output['actors'].append(item)
    if action == 'logs':
        import glob
        uids={r['user_id'] for r in output['actors'] if r.get('exists')}
        events=[]
        for file in glob.glob('/app/data/diagnostics/requests-*.jsonl*'):
            with open(file) as handle:
                for line in handle:
                    try: event=json.loads(line)
                    except ValueError: continue
                    if event.get('user_id') not in uids or event.get('ts',0)<request.get('since',now-3600):continue
                    if event.get('event') not in ('request_end','http_rejected','browser_report'):continue
                    events.append({k:event[k] for k in ('user_id','request_id','event','route','status','account_id','entitlement_id','ts','reason','outcome','error_location','upstream_status','journey_id','turn_id','related_request_id') if k in event})
        output['diagnostics']=events
    return output
