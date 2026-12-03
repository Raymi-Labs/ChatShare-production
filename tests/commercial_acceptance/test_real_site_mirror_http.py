"""Real site + real mirror control over loopback HTTP, with separate SQLite DBs.

Only email delivery and payment provider notification are synthetic. MirrorClient,
FastAPI authentication, commerce transactions, templates and reconciliation are real.
No upstream ChatGPT request, real mail, payment or personal browser is used.
"""
import hashlib
import socket
import threading
import time
from contextlib import contextmanager
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient


@contextmanager
def loopback_server(app, sock=None):
    if sock is None:
        sock=socket.socket()
        sock.bind(('127.0.0.1',0))
    origin='http://127.0.0.1:'+str(sock.getsockname()[1])
    server=uvicorn.Server(uvicorn.Config(app,log_level='error',access_log=False,timeout_graceful_shutdown=3))
    thread=threading.Thread(target=server.run,kwargs={'sockets':[sock]},daemon=True)
    thread.start()
    try:
        deadline=time.monotonic()+10
        while not server.started:
            if not thread.is_alive() or time.monotonic()>deadline:
                raise RuntimeError('test HTTP server did not start')
            time.sleep(.01)
        yield origin
    finally:
        server.should_exit=True
        thread.join(timeout=10)
        sock.close()
        assert not thread.is_alive(),'test-owned HTTP server leaked'


class Mail:
    def __init__(self):self.sent=[]
    async def send_code(self,email,code,purpose):self.sent.append((email,code,purpose))
    def code(self,email,purpose):return next(c for e,c,p in reversed(self.sent) if e==email and p==purpose)


@pytest.fixture
def integrated(tmp_path,mirror_db,now,monkeypatch):
    from chatshare_site.web import create_app
    from mirror_control import clock, commerce
    from mirror_control import web as mirror_web
    current=[now]
    monkeypatch.setattr(clock,'now',lambda:current[0])
    for aid,policy in [('five','shared_5'),('three','shared_3'),('one','exclusive'),('pro-five','shared_5')]:
        mirror_db.write_now(lambda c,a=aid,p=policy:commerce.set_policy_on(c,a,p,now))
    secret='synthetic-only-client-secret-1234567890'
    internal='synthetic-only-internal-secret-1234567890'
    mirror=mirror_web.build(mirror_db,origin='http://127.0.0.1',mirror_origin='https://mirror.example.test',entry_key=internal,clients={'business':{'secret':secret,'tiers':['plus','pro'],'max_ttl':365*86400}})
    faults={'activation_unavailable':False}
    @mirror.middleware('http')
    async def inject_control_outage(request,call_next):
        if faults['activation_unavailable'] and request.url.path.endswith('/activate'):
            from fastapi.responses import JSONResponse
            return JSONResponse({'error':'synthetic_temporary_outage'},status_code=503)
        return await call_next(request)
    with loopback_server(mirror) as mirror_origin:
        settings=dict(database_path=str(tmp_path/'business.sqlite3'),base_url='http://testserver',session_secret='synthetic-session-secret-123456789012345',epay_url='https://pay.example.test',epay_pid='test-merchant',epay_key='synthetic-provider-key',mirror_url=mirror_origin,mirror_entry_origin='https://mirror.example.test',mirror_client_id='business',mirror_secret=secret,secure_cookies=False,testing=True)
        mail=Mail();app=create_app(settings,mailer=mail,clock=lambda:current[0])
        with TestClient(app) as client, httpx.Client(base_url=mirror_origin,trust_env=False) as control:
            yield dict(client=client,control=control,app=app,db=mirror_db,clock=current,mail=mail,settings=settings,internal=internal,faults=faults,headers={'x-mirror-client':'business','authorization':'Bearer '+secret})


def post(client,path,data,**extra):
    csrf=client.get('/api/session').json()['csrf_token']
    return client.post(path,json=data,headers={'x-csrf-token':csrf,**extra})


def register(env,email='integrated@example.test'):
    c=env['client'];r=post(c,'/api/auth/code',dict(email=email,purpose='register'));assert r.status_code==200,r.text
    r=post(c,'/api/auth/register',dict(email=email,password='Synthetic-Passphrase-42',code=env['mail'].code(email,'register')));assert r.status_code==200,r.text
    return c.get('/api/session').json()['user']


def order(env,product='plus-shared_5-day',key='http-integration-order-1'):
    r=post(env['client'],'/api/orders',dict(product_id=product,request_key=key));assert r.status_code==200,r.text
    return r.json()['order']


def pay(env,o,txn='SYNTHETIC-HTTP-PAYMENT-1'):
    fields=dict(pid=env['settings']['epay_pid'],trade_no=txn,out_trade_no=o['id'],type='alipay',name='Synthetic integration',money=f"{o['price_cents']/100:.2f}",trade_status='TRADE_SUCCESS')
    canonical='&'.join(f'{k}={fields[k]}' for k in sorted(fields))
    fields['sign']=hashlib.md5((canonical+env['settings']['epay_key']).encode()).hexdigest();fields['sign_type']='MD5'
    return env['client'].get('/payments/epay/notify?'+urlencode(fields))


def reconcile(env):
    return env['client'].portal.call(env['app'].state.service.reconcile_pending)


def test_acceptance_http_borrows_and_releases_seat_on_original_control(integrated,tmp_path,monkeypatch):
    from uuid import uuid4

    from chatshare_site import qa_bridge
    from chatshare_site.web import create_app
    from mirror_control import commerce, qa_seat, runtime

    e=integrated
    at=e['clock'][0]
    register(e)
    assert pay(e,order(e)).text=='success'
    reconcile(e)
    buyer=e['client'].get('/api/entitlements').json()['entitlements'][0]
    grant=buyer['grant_id']
    aid=e['db'].read_now(lambda c: c.execute(
        'SELECT account_id FROM pb_leases WHERE lease_id=?',(grant,)).fetchone()[0])
    def seed(c):
        c.execute("UPDATE accounts SET client_profile_source='linux-chrome' WHERE account_id=?",(aid,))
        c.execute("INSERT OR REPLACE INTO account_health(account_id,state,checked_at) VALUES (?,'ok',?)",(aid,at))
        runtime.claim_on(c,aid,'fixture-original-runtime',3600,at)
    e['db'].write_now(seed)
    mirror=e['control']
    headers={'x-mirror-internal-key':e['internal']}
    buyer_url=e['client'].get('/api/entitlements/'+buyer['id']+'/entry').json()['entry_url']
    buyer_ticket=parse_qs(urlsplit(buyer_url).query)['t'][0]
    buyer_reply=mirror.post('/internal/entry/consume',json={'ticket':buyer_ticket},headers=headers)
    assert buyer_reply.status_code==200
    binding_fields=('grant_id','account_id','seat','binding_id')
    buyer_binding={k:buyer_reply.json()[k] for k in binding_fields}
    existing=e['db'].read_now(lambda c: commerce.occupied_on(c,aid,at))
    run=str(uuid4())
    offer=tmp_path/'qa-offer'
    consume=qa_bridge.consume_offer
    monkeypatch.setattr(qa_bridge,'consume_offer',lambda _path,uid,now: consume(offer,uid,now))
    settings=dict(e['settings'],database_path=str(tmp_path/'qa-business.sqlite3'),
                  base_url=qa_bridge.STAGING, qa_seat_subject='fixture',qa_seat_offer_file='/run/chatshare-qa/offer.json')
    stage=create_app(settings,mailer=e['mail'],clock=lambda:at)
    with TestClient(stage,base_url=qa_bridge.STAGING) as c:
        user=register(dict(client=c,mail=e['mail']),email='wy-fixture@example.test')
        object.__setattr__(stage.state.settings,'qa_seat_subject',user['id'])
        assert not c.get('/api/entitlements').json()['entitlements']
        try:
            ticket=e['db'].write_now(lambda db: qa_seat.open_on(
                db,run_id=run,account_id=aid,instance_id='fixture-original-runtime',at=at))
            import json
            offer.write_text(json.dumps(dict(subject=user['id'],ticket=ticket,expires_at=at+60)))
            offer.chmod(0o600)
            endpoint='/api/acceptance/runtime-seat/enter'
            csrf=c.get('/api/session').json()['csrf_token']
            redirect=c.post(endpoint,headers={'x-csrf-token':csrf,'Origin':qa_bridge.STAGING},
                            follow_redirects=False)
            assert redirect.status_code==303 and urlsplit(redirect.headers['location']).netloc=='mirror.chatshare.tv'
            result=mirror.post('/internal/entry/consume',json={
                'ticket':parse_qs(urlsplit(redirect.headers['location']).query)['t'][0]},headers=headers)
            assert result.status_code==200
            qa_binding={k:result.json()[k] for k in binding_fields}
            assert qa_binding['account_id']==buyer_binding['account_id']
            assert qa_binding['binding_id']!=buyer_binding['binding_id']
            assert e['db'].read_now(lambda db: commerce.occupied_on(db,aid,at))==existing+1
            swapped={**qa_binding,'seat':buyer_binding['seat'],'binding_id':buyer_binding['binding_id']}
            assert mirror.post('/internal/entry/validate',json=swapped,headers=headers).status_code==403
        finally:
            e['db'].write_now(lambda db: qa_seat.close_on(db,run,at))
    assert e['db'].read_now(lambda db: commerce.occupied_on(db,aid,at))==existing
    assert mirror.post('/internal/entry/validate',json=qa_binding,headers=headers).status_code==403
    assert mirror.post('/internal/entry/validate',json=buyer_binding,headers=headers).status_code==200


def test_actual_http_payment_reservation_activation_ticket_and_expiry(integrated):
    e=integrated;c=e['client'];now=e['clock'][0]
    register(e)
    o=order(e)
    assert e['db'].read_now(lambda db:db.execute('SELECT COUNT(*) FROM commerce_reservations').fetchone()[0])==1
    assert e['db'].read_now(lambda db:db.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==0
    # Public HTML and return URL must not pretend a pending order is activated.
    assert '完成付款，开始使用。' in c.get('/pay',params={'order_id':o['id']}).text
    c.get('/payments/epay/return',params={'out_trade_no':o['id'],'trade_status':'TRADE_SUCCESS'})
    assert c.get('/api/orders/'+o['id']).json()['order']['status']=='pending_payment'
    assert pay(e,o).text=='success'
    pending=c.get('/api/orders/'+o['id']).json()['order']
    assert pending['status']=='paid_pending' and pending['expires_at'] is None
    assert '款已收到，等待开通。' in c.get('/pay',params={'order_id':o['id']}).text
    reconcile(e)
    active=c.get('/api/orders/'+o['id']).json()['order']
    assert active['status']=='active' and active['expires_at']==now+86400
    assert '服务已开通。' in c.get('/pay',params={'order_id':o['id']}).text
    ent=c.get('/api/entitlements').json()['entitlements'][0]
    assert f'data-enter="{ent["id"]}"' in c.get('/app').text
    response=c.get('/api/entitlements/'+ent['id']+'/entry');assert response.status_code==200,response.text
    entry=response.json()['entry_url'];assert urlsplit(entry).netloc=='mirror.example.test'
    token=parse_qs(urlsplit(entry).query)['t'][0]
    consumed=e['control'].post('/internal/entry/consume',json={'ticket':token},headers={'x-mirror-internal-key':e['internal']})
    assert consumed.status_code==200,consumed.text
    binding=consumed.json()
    validation={key:binding[key] for key in ('grant_id','account_id','seat','binding_id')}
    assert e['control'].post('/internal/entry/validate',json=validation,headers={'x-mirror-internal-key':e['internal']}).status_code==200
    assert e['control'].post('/internal/entry/consume',json={'ticket':token},headers={'x-mirror-internal-key':e['internal']}).status_code==403
    # Duplicate provider notification stays one grant and one entitlement.
    assert pay(e,o).text=='success';reconcile(e)
    assert e['db'].read_now(lambda db:db.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==1
    assert len(c.get('/api/entitlements').json()['entitlements'])==1
    e['clock'][0]=active['expires_at']
    assert c.get('/api/entitlements/'+ent['id']+'/entry').status_code==403
    assert e['control'].post('/internal/entry/validate',json=validation,headers={'x-mirror-internal-key':e['internal']}).status_code==403
    html=c.get('/app').text
    assert f'data-enter="{ent["id"]}"' not in html and '服务不可进入' in html


def test_real_capacity_shared_three_blocks_fourth_http_order(integrated):
    e=integrated;c=e['client']
    # This is a single-account 3-seat boundary, not a static policy partition.
    e['db'].write_now(lambda db:db.execute("UPDATE accounts SET status='paused' WHERE account_id='five'"))
    for i in range(3):
        register(e,f'buyer{i}@example.test')
        created=order(e,'plus-shared_3-day',f'capacity-order-{i:04}')
        assert created['status']=='pending_payment'
        assert post(c,'/api/auth/logout',{}).status_code==200
    register(e,'buyer4@example.test')
    r=post(c,'/api/orders',dict(product_id='plus-shared_3-day',request_key='capacity-order-overflow'))
    assert r.status_code==409,r.text
    cap=c.get('/api/capacity',params={'tier':'plus','pool_policy':'shared_3'}).json()
    assert cap['available_seats']==0
    assert e['db'].read_now(lambda db:db.execute("SELECT COUNT(*) FROM commerce_reservations WHERE pool_policy='shared_3' AND state='reserved'").fetchone()[0])==3


def test_real_http_isolation_csrf_and_configured_entry_origin(integrated):
    e=integrated;c=e['client'];register(e);o=order(e);assert pay(e,o).text=='success';reconcile(e)
    ent=c.get('/api/entitlements').json()['entitlements'][0]
    csrf=c.get('/api/session').json()['csrf_token']
    assert c.post('/enter/'+ent['id'],json={},headers={'x-csrf-token':csrf,'origin':'https://evil.example.test'}).status_code==403
    assert c.post('/enter/'+ent['id'],json={}).status_code==403
    redirect=c.post('/enter/'+ent['id'],json={},headers={'x-csrf-token':csrf},follow_redirects=False)
    assert redirect.status_code==303 and urlsplit(redirect.headers['location']).netloc=='mirror.example.test'
    assert e['control'].get('/v1/grants/'+ent['grant_id']).status_code==401
    assert e['control'].post('/internal/entry/consume',json={'ticket':'synthetic-invalid'}).status_code==403
    post(c,'/api/auth/logout',{});register(e,'other@example.test')
    assert c.get('/api/entitlements/'+ent['id']+'/entry').status_code==404
    assert c.get('/api/orders/'+o['id']).status_code==404
    # Display helpers must not expose raw synthetic account/credential values.
    for path in ['/app','/orders','/plans','/help']:
        html=c.get(path).text
        assert 'synthetic-not-a-real-token' not in html
        assert e['settings']['mirror_secret'] not in html


def test_local_background_browser_real_site_forms_and_states(integrated,tmp_path):
    """Explicit opt-in: requires local macOS helper, never silently substitutes headless."""
    import asyncio
    import contextlib
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    from chatshare_site.web import create_app
    if os.environ.get('CHATSHARE_LOCAL_BROWSER')!='1':
        pytest.skip('Run explicitly with CHATSHARE_LOCAL_BROWSER=1; local headful browser only')
    assert sys.platform=='darwin','No headless fallback for this evidence path'
    outbox=tmp_path/'synthetic-mail.json'
    evidence=Path(os.environ.get('CHATSHARE_BROWSER_EVIDENCE',str(tmp_path/'screenshots')))
    evidence.mkdir(parents=True,exist_ok=True)
    class FileMail:
        def __init__(self):self.values=[]
        async def send_code(self,email,code,purpose):
            self.values.append(dict(email=email,code=code,purpose=purpose))
            outbox.write_text(json.dumps(self.values))
    sock=socket.socket();sock.bind(('127.0.0.1',0))
    origin='http://127.0.0.1:'+str(sock.getsockname()[1])
    cfg=dict(integrated['settings'],base_url=origin,database_path=str(tmp_path/'browser-business.sqlite3'),
             admin_emails='browser@example.test',ops_report_dir=str(tmp_path))
    app=create_app(cfg,mailer=FileMail(),clock=lambda:integrated['clock'][0])
    original=app.router.lifespan_context
    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with original(app):
            async def reconcile_loop():
                while True:
                    await asyncio.sleep(.1)
                    await app.state.service.reconcile_pending()
            task=asyncio.create_task(reconcile_loop())
            try:yield
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):await task
    app.router.lifespan_context=lifespan
    with loopback_server(app,sock):
        script=Path(__file__).with_name('real_frontend_browser.cjs')
        result=subprocess.run(['node',str(script),origin,str(outbox),str(evidence)],capture_output=True,text=True,timeout=90)
        assert result.returncode==0,result.stdout+'\n'+result.stderr
        payload=json.loads(result.stdout.strip().splitlines()[-1])
        assert len(payload['checks'])==7
        assert payload['pageErrors']==payload['externalRequests']==[]


def test_real_http_renewal_keeps_account_and_old_remaining_time(integrated):
    e=integrated;c=e['client'];register(e);o=order(e);assert pay(e,o).text=='success';reconcile(e)
    original=c.get('/api/entitlements').json()['entitlements'][0]
    before=e['db'].read_now(lambda db:dict(db.execute('SELECT * FROM pb_leases WHERE lease_id=?',(original['grant_id'],)).fetchone()))
    e['clock'][0]+=120
    r=post(c,'/api/orders',dict(product_id='plus-shared_5-month',renew_grant_id=original['grant_id'],request_key='real-renewal-key-0001'))
    assert r.status_code==200,r.text
    renewal=r.json()['order'];assert pay(e,renewal,txn='SYNTHETIC-RENEWAL-1').text=='success';reconcile(e)
    after=c.get('/api/entitlements').json()['entitlements']
    assert len(after)==1 and after[0]['grant_id']==original['grant_id']
    assert after[0]['expires_at']==original['expires_at']+2592000
    current=e['db'].read_now(lambda db:dict(db.execute('SELECT * FROM pb_leases WHERE lease_id=?',(original['grant_id'],)).fetchone()))
    assert current['account_id']==before['account_id']
    assert current['expires_at']==after[0]['expires_at']
    assert pay(e,renewal,txn='SYNTHETIC-RENEWAL-1').text=='success';reconcile(e)
    assert c.get('/api/entitlements').json()['entitlements'][0]['expires_at']==after[0]['expires_at']


def test_real_http_activation_outage_restarts_from_durable_paid_state(integrated,refresh_slot_observation):
    from chatshare_site.web import create_app
    e=integrated;c=e['client'];register(e);o=order(e)
    e['faults']['activation_unavailable']=True
    assert pay(e,o).text=='success';reconcile(e)
    pending=c.get('/api/orders/'+o['id']).json()['order']
    assert pending['status']=='paid_pending' and pending['expires_at'] is None
    assert e['db'].read_now(lambda db:db.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==0
    e['clock'][0]+=3600
    refresh_slot_observation(e['db'],e['clock'][0])
    e['faults']['activation_unavailable']=False
    restarted=create_app(e['settings'],mailer=e['mail'],clock=lambda:e['clock'][0])
    with TestClient(restarted) as fresh:
        fresh.portal.call(restarted.state.service.reconcile_pending)
        assert post(fresh,'/api/auth/login',dict(email='integrated@example.test',password='Synthetic-Passphrase-42')).status_code==200
        active=fresh.get('/api/orders/'+o['id']).json()['order']
        assert active['status']=='active' and active['expires_at']==e['clock'][0]+86400
        fresh.portal.call(restarted.state.service.reconcile_pending)
        assert e['db'].read_now(lambda db:db.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==1


def test_stale_runtime_after_payment_waits_then_activates_without_new_charge(integrated):
    e=integrated;c=e['client'];at=e['clock'][0]
    register(e)
    o=order(e,product='plus-shared_5-day')
    e['clock'][0]=at+901
    assert pay(e,o).text=='success'
    reconcile(e)
    waiting=c.get('/api/orders/'+o['id']).json()['order']
    assert waiting['status']=='paid_pending'
    assert waiting['expires_at'] is None
    assert e['db'].read_now(lambda db:db.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==0
    e['clock'][0]+=16
    e['db'].write_now(lambda db:db.execute('UPDATE slot_snapshots SET last_synced_at=?',(e['clock'][0],)))
    reconcile(e)
    active=c.get('/api/orders/'+o['id']).json()['order']
    assert active['status']=='active'
    assert active['expires_at']==e['clock'][0]+86400
    assert e['db'].read_now(lambda db:db.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==1


@pytest.fixture
def dynamic_inventory(integrated):
    e=integrated
    from mirror_control import commerce
    def enroll(c):
        # Keep unrelated synthetic accounts out of this scenario; never alter live fixtures.
        c.execute("UPDATE accounts SET status='paused' WHERE account_id IN ('one','pro-five')")
        for aid in ('five','three'):
            commerce.set_policy_on(c,aid,'unassigned',e['clock'][0])
    e['db'].write_now(enroll)
    return e


def test_dynamic_http_packs_existing_car_and_keeps_other_account_unassigned(dynamic_inventory):
    e=dynamic_inventory;c=e['client']
    for i in range(5):
        register(e,f'packed{i}@example.test')
        o=order(e,key=f'packed-order-{i:04}')
        assert pay(e,o,txn=f'SYNTHETIC-PACKED-{i}').text=='success'
        reconcile(e)
        assert c.get('/api/orders/'+o['id']).json()['order']['status']=='active'
        assert post(c,'/api/auth/logout',{}).status_code==200
    used=e['db'].read_now(lambda db:db.execute('SELECT account_id,COUNT(*) FROM pb_leases GROUP BY account_id').fetchall())
    assert len(used)==1 and used[0][1]==5
    assert e['db'].read_now(lambda db:db.execute("SELECT COUNT(*) FROM commerce_policies WHERE account_id IN ('five','three')").fetchone()[0])==1
    register(e,'packed-six@example.test')
    o=order(e,key='packed-order-sixth')
    rid=e['app'].state.service.db.one('SELECT reservation_id FROM orders WHERE id=?',(o['id'],))['reservation_id']
    reserved=e['db'].read_now(lambda db:db.execute('SELECT account_id FROM commerce_reservations WHERE reservation_id=?',(rid,)).fetchone()[0])
    assert reserved!=used[0][0]
    assert e['db'].read_now(lambda db:db.execute("SELECT COUNT(*) FROM commerce_policies WHERE account_id IN ('five','three')").fetchone()[0])==2


def test_dynamic_http_late_payment_reallocates_same_product_without_duplicate(dynamic_inventory):
    e=dynamic_inventory;c=e['client'];register(e,'late@example.test')
    o=order(e,key='late-original-order')
    original=e['db'].read_now(lambda db:db.execute('SELECT account_id FROM commerce_reservations WHERE reservation_id=?',(e['app'].state.service.db.one('SELECT reservation_id FROM orders WHERE id=?',(o['id'],))['reservation_id'],)).fetchone()[0])
    assert post(c,'/api/auth/logout',{}).status_code==200
    e['clock'][0]+=901
    e['db'].write_now(lambda db:db.execute('UPDATE slot_snapshots SET last_synced_at=?',(e['clock'][0],)))
    register(e,'new-three@example.test')
    newer=order(e,product='plus-shared_3-day',key='late-new-three-order')
    assigned=e['db'].read_now(lambda db:db.execute('SELECT account_id FROM commerce_reservations WHERE reservation_id=?',(e['app'].state.service.db.one('SELECT reservation_id FROM orders WHERE id=?',(newer['id'],))['reservation_id'],)).fetchone()[0])
    assert assigned==original
    assert pay(e,o,txn='SYNTHETIC-LATE-RELOCATE').text=='success';reconcile(e)
    assert pay(e,o,txn='SYNTHETIC-LATE-RELOCATE').text=='success';reconcile(e)
    grants=e['db'].read_now(lambda db:db.execute('SELECT l.account_id,g.pool_policy FROM pb_leases l JOIN commerce_grants g ON g.grant_id=l.lease_id').fetchall())
    assert len(grants)==1 and grants[0][0]!=original and grants[0][1]=='shared_5'
    assert c.get('/api/entitlements').json()['entitlements']==[]


def test_dynamic_http_cancellation_releases_type_for_next_product(dynamic_inventory):
    e=dynamic_inventory;c=e['client'];register(e)
    o=order(e,key='cancel-five-type')
    assert post(c,'/api/orders/'+o['id']+'/cancel',{}).status_code==200
    n=order(e,product='plus-shared_3-day',key='replace-with-three')
    holds=e['db'].read_now(lambda db:db.execute("SELECT pool_policy FROM commerce_reservations WHERE state='reserved'").fetchall())
    assert len(holds)==1 and holds[0][0]=='shared_3'
    assert pay(e,n,txn='SYNTHETIC-REPLACE-TYPE').text=='success';reconcile(e)
    ent=c.get('/api/entitlements').json()['entitlements']
    assert len(ent)==1 and ent[0]['pool_policy']=='shared_3'


def test_missing_callback_query_recovery_uses_real_control_and_unique_grant(integrated):
    from chatshare_site.payment_query import verified_result
    e=integrated;c=e['client'];register(e);o=order(e)
    service=e['app'].state.service
    class Channel:
        async def query(self,order):
            return verified_result(service.settings,order,dict(code=1,pid=service.settings.epay_pid,
                out_trade_no=order['id'],type='alipay',money='3.90',status=1,trade_no='QUERY-REAL-CONTROL'))
    service.payment_query=Channel()
    e['clock'][0]+=31
    c.portal.call(service.reconcile_payments)
    reconcile(e)
    active=c.get('/api/orders/'+o['id']).json()['order']
    assert active['status']=='active' and active['expires_at']==e['clock'][0]+86400
    assert pay(e,o,txn='QUERY-REAL-CONTROL').text=='success'
    reconcile(e)
    assert e['db'].read_now(lambda db:db.execute('SELECT COUNT(*) FROM commerce_grants').fetchone()[0])==1
    assert len(c.get('/api/entitlements').json()['entitlements'])==1
    ent=c.get('/api/entitlements').json()['entitlements'][0]
    assert ent['expires_at']==active['expires_at']
    assert c.get('/api/entitlements/'+ent['id']+'/entry').status_code==200
