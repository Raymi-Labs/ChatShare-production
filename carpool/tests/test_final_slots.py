import json
import pytest
from carpool import accounts, clock, serviceability, slot_mapping, slot_egress, slots
from carpool import slot_observability as snapshots
from tests.conftest import add_account
from tests.test_slot_onboarding import seed_slot, verified
from tests.test_slot_onboarding import client
from tests.test_review3_onboarding import imported, export_setup
from tests.test_slot_worker import worker


@pytest.mark.parametrize('field,value', [('slot_state','mapped'), ('slot_state','unverified'),
    ('last_synced_at',0), ('last_synced_at','expired'), ('status','stopped'), ('chrome_ready',0),
    ('schedulable',0), ('last_error','probe_error'), ('last_error','egress_drift')])
def test_new_sales_require_verified_fresh_running_runtime(db, at, monkeypatch, field, value):
    monkeypatch.setattr(clock,'now',lambda:at)
    sid, aid = imported(db,at)
    assert db.read_now(lambda c:serviceability.get_on(c,aid)) is not None
    value = at - 900 if value == 'expired' else value
    table = 'accounts' if field == 'slot_state' else 'slot_snapshots'
    db.write_now(lambda c:c.execute(f'UPDATE {table} SET {field}=?',(value,)))
    assert db.read_now(lambda c:serviceability.get_on(c,aid)) is None
    assert db.read_now(lambda c:serviceability.serviceable_on(c,aid)) is not None


def test_freshness_boundary_and_busy_not_service_capacity(db,at,monkeypatch):
    monkeypatch.setattr(clock,'now',lambda:at)
    _,aid=imported(db,at)
    db.write_now(lambda c:c.execute('UPDATE slot_snapshots SET inflight=max_concurrency,last_synced_at=?',(at-899,)))
    assert db.read_now(lambda c:serviceability.get_on(c,aid)) is not None
    monkeypatch.setattr(clock,'now',lambda:at+1)
    assert db.read_now(lambda c:serviceability.get_on(c,aid)) is None
    assert db.read_now(lambda c:serviceability.serviceable_on(c,aid)) is not None


@pytest.mark.parametrize('slot_id', ['missing-snapshot', ''])
def test_missing_snapshot_never_sells_but_keeps_direct_service(db,at,monkeypatch,slot_id):
    monkeypatch.setattr(clock,'now',lambda:at)
    add_account(db,'no-snapshot')
    db.write_now(lambda c:c.execute("UPDATE accounts SET slot_state='ready',slot_id=? WHERE account_id='no-snapshot'",(slot_id,)))
    assert db.read_now(lambda c:serviceability.get_on(c,'no-snapshot')) is None
    assert db.read_now(lambda c:serviceability.serviceable_on(c,'no-snapshot')) is not None


def test_repeat_ready_mapping_preserves_export_and_changed_mapping_is_candidate(db,at,monkeypatch):
    monkeypatch.setattr(clock,'now',lambda:at)
    sid,aid,job,payload=export_setup(db,at)
    monkeypatch.setattr(slot_mapping,'SEED',{aid[:8]:(sid,'plus-01')})
    before=db.read_now(lambda c:dict(accounts.get_on(c,aid)))
    slot_mapping_batch=db.write_now(lambda c:slot_mapping.apply_on(c,'admin',at))
    assert db.read_now(lambda c:dict(accounts.get_on(c,aid)))==before
    assert before['slot_state']=='ready' and before['slot_webchat']
    called=[]
    monkeypatch.setattr(worker.chrome_transport,'route',lambda *a:{})
    async def capture(*args,**kw): called.append(args); return payload
    monkeypatch.setattr(worker.chrome_transport,'request',capture)
    monkeypatch.setattr(worker,'apply_export',lambda *a,**kw:2)
    worker.run_job(db,{},job)
    assert called and called[0][2].endswith('/plus-01/capture')
    other=seed_slot(db,at,'other-slot')
    monkeypatch.setattr(slot_mapping,'SEED',{aid[:8]:(other,'plus-01')})
    db.write_now(lambda c:slot_mapping.apply_on(c,'admin',at+1))
    assert db.read_now(lambda c:dict(accounts.get_on(c,aid)))==before
    row=db.read_now(slot_mapping.latest_on)['rows'][0]
    assert row['state']=='pending' and row['new']['slot_id']==other


def test_egress_observation_never_publishes_and_approval_is_fenced(db,at,monkeypatch):
    monkeypatch.setattr(clock,'now',lambda:at)
    sid,aid=imported(db,at)
    proxy={'scheme':'socks5','host':'tokyo.test','port':1080,'username':'synthetic','password':'synthetic'}
    data=snapshots.normalize({'id':sid},proxy={**proxy,'exit_ip':'192.0.2.9','timezone':'Asia/Tokyo'})
    before=db.read_now(lambda c:accounts.credentials_for_on(c,aid))
    assert db.read_now(lambda c:serviceability.serviceable_on(c,aid)) is not None
    db.write_now(lambda c:slot_egress.save_on(c,sid,proxy,data,at))
    assert db.read_now(lambda c:accounts.credentials_for_on(c,aid))==before
    snap=db.read_now(lambda c:snapshots.get_on(c,sid,at))
    assert snap['drift'] and not snap['available']
    assert db.read_now(lambda c:serviceability.get_on(c,aid)) is None
    with pytest.raises(ValueError): db.write_now(lambda c:slot_egress.approve_on(c,sid,proxy,data,at,actor='admin',confirmed=False,expected_revision=snap['revision']))
    with pytest.raises(ValueError): db.write_now(lambda c:slot_egress.approve_on(c,sid,proxy,data,at,actor='admin',confirmed=True,expected_revision=snap['revision']-1))
    db.write_now(lambda c:slot_egress.approve_on(c,sid,proxy,data,at,actor='admin',confirmed=True,expected_revision=snap['revision'], runtime={'runtime_ready':True,'timezone':'Asia/Tokyo','proxy_id':'','exit_ip':'192.0.2.9','observed_timezone':'Asia/Tokyo'}))
    after=db.read_now(lambda c:accounts.credentials_for_on(c,aid))
    assert after['proxy'].endswith('@tokyo.test:1080') and after['client']['timezone']=='Asia/Tokyo'
    assert after['binding_revision']==before['binding_revision']+1 and after['version']==before['version']
    assert db.read_now(lambda c:serviceability.get_on(c,aid)) is None # needs fresh validation


@pytest.mark.parametrize('kind',['legacy','unreachable','stale','export'])
def test_recovery_failure_keeps_current_valid_credentials(db,at,monkeypatch,kind):
    monkeypatch.setattr(clock,'now',lambda:at)
    sid,aid,job,payload=export_setup(db,at)
    if kind=='legacy': db.write_now(lambda c:c.execute("UPDATE accounts SET client_profile_source='legacy'"))
    if kind=='stale': db.write_now(lambda c:c.execute('UPDATE slot_snapshots SET last_synced_at=0'))
    before=db.read_now(lambda c:accounts.credentials_for_on(c,aid))
    monkeypatch.setattr(worker.chrome_transport,'route',lambda *a:{})
    async def failed(*args,**kw): raise ValueError('chrome_service_unreachable' if kind=='unreachable' else 'export_invalid')
    monkeypatch.setattr(worker.chrome_transport,'request',failed)
    worker.run_job(db,{},job)
    assert before and db.read_now(lambda c:accounts.credentials_for_on(c,aid))==before
    assert db.read_now(lambda c:serviceability.serviceable_on(c,aid)) is not None
    db.write_now(lambda c:c.execute("UPDATE account_credentials SET session_token='',jar='{}'"))
    assert db.read_now(lambda c:accounts.credentials_for_on(c,aid)) is None
    assert db.read_now(lambda c:serviceability.serviceable_on(c,aid)) is None


def test_pending_legacy_recovery_is_quarantined_before_claim(db,at,monkeypatch):
    monkeypatch.setattr(clock,'now',lambda:at)
    _,aid,job,_=export_setup(db,at)
    db.write_now(lambda c:c.execute("UPDATE accounts SET client_profile_source='legacy'"))
    db.write_now(lambda c:c.execute("UPDATE slot_jobs SET state='queued' WHERE id=?",(job['id'],)))
    before=db.read_now(lambda c:accounts.credentials_for_on(c,aid))
    assert db.write_now(lambda c:slots.quarantine_legacy_exports_on(c,at))==1
    assert db.write_now(lambda c:slots.claim_next_on(c,at)) is None
    assert db.read_now(lambda c:accounts.credentials_for_on(c,aid))==before
    assert db.read_now(lambda c:serviceability.serviceable_on(c,aid)) is not None
    row=db.read_now(lambda c:c.execute('SELECT * FROM slot_jobs WHERE id=?',(job['id'],)).fetchone())
    assert row['detail']=='recovery_migration_required'


@pytest.mark.parametrize('ready',[False,True])
def test_sync_preserves_observation_and_runtime_is_measured(db,at,monkeypatch,ready):
    from carpool import chrome_worker as cw
    monkeypatch.setattr(clock,'now',lambda:at)
    sid,aid=imported(db,at)
    before=db.read_now(lambda c:accounts.credentials_for_on(c,aid))
    proxy=dict(id='tokyo',host='tokyo.test',port=1080,scheme='socks5',username='synthetic',password='synthetic',
               exit_ip='192.0.2.9',timezone='Asia/Tokyo')
    def panel(cfg,path):
        if path.endswith('fleet-status'):return {'items':[{'id':sid,'runtime_kind':'docker'}]}
        if path.endswith('proxies'):return {'proxies':[proxy]}
        if path=='/admin/quota':return {'accounts':[]}
        return {'vm':dict(id=sid,proxy_id='tokyo',status='running',schedulable=True,max_concurrency=4,weight=1)}
    monkeypatch.setattr(cw.chrome_transport,'route',lambda *a:dict(timezone='Asia/Tokyo',proxy_id='tokyo'))
    calls=[]
    monkeypatch.setattr(cw.chrome_transport,'runtime_ready',lambda route:calls.append('probe') or ready)
    cw.sync(db,{'slot_routes':{sid:{'tiers':['plus']}}},read_panel=panel)
    row=db.read_now(lambda c:snapshots.get_on(c,sid,at))
    assert calls==['probe'] and bool(row['chrome_ready'])==ready
    assert row['exit_ip']=='192.0.2.9' and row['proxy_timezone']=='Asia/Tokyo' and row['drift']
    assert db.read_now(lambda c:accounts.credentials_for_on(c,aid))==before
    assert db.read_now(lambda c:serviceability.get_on(c,aid)) is None


def test_https_uses_explicit_authority_allowlist():
    from carpool.private_endpoint import allowed
    assert allowed('https://172.30.0.1:8793','172.30.0.1')
    assert allowed('https://runtime.example.test:443',trusted_authorities=['runtime.example.test:443'])
    for url in ('https://8.8.8.8:443','https://untrusted.test:443','https://runtime.example.test',
                'https://runtime.example.test:444','http://runtime.example.test:443'):
        assert not allowed(url,trusted_authorities=['runtime.example.test:443'])


async def test_console_drift_requires_approved_candidate_and_fresh_probe(client,db,monkeypatch):
    import re
    from carpool import chrome_worker as cw
    now=clock.now();sid,aid=imported(db,now)
    db.write_now(lambda c:c.execute("UPDATE slot_snapshots SET last_error='egress_drift',exit_ip='192.0.2.9',proxy_timezone='Asia/Tokyo',proxy_id='tokyo',revision=revision+1 WHERE slot_id=?",(sid,)))
    before=db.read_now(lambda c:accounts.credentials_for_on(c,aid))
    c,_=client
    page=await c.get('/console/fleet?view=vm')
    assert 'egress_drift' in page.text
    csrf=re.search(r'data-csrf="([^"]+)"',page.text)[1]
    revision=db.read_now(lambda c:snapshots.get_on(c,sid,now))['revision']
    route={'runtime_ready':True,'timezone':'Asia/Tokyo','proxy_id':'tokyo'}
    monkeypatch.setattr(cw.chrome_transport,'route',lambda *a:dict(route))
    monkeypatch.setattr(cw.chrome_transport,'runtime_ready',lambda *a:True)
    monkeypatch.setattr(cw,'probe_egress',lambda url:{'exit_ip':'192.0.2.9','timezone':'Asia/Tokyo'})
    data={'_csrf':csrf,'confirmed':'yes','revision':str(revision)}
    response=await c.post('/console/slots/'+sid+'/approve-egress',data=data,headers={'Origin':'http://test'})
    assert response.status_code==409
    assert db.read_now(lambda c:accounts.credentials_for_on(c,aid))==before
    route['approved_proxy_url']='socks5h://synthetic:synthetic@tokyo.test:1080'
    response=await c.post('/console/slots/'+sid+'/approve-egress',data=data,headers={'Origin':'http://test'})
    assert response.status_code==303
    after=db.read_now(lambda c:accounts.credentials_for_on(c,aid))
    assert after['proxy']==route['approved_proxy_url'] and after['client']['timezone']=='Asia/Tokyo'
    assert after['binding_revision']==before['binding_revision']+1
    assert db.read_now(lambda c:serviceability.get_on(c,aid)) is None


@pytest.mark.parametrize('condition',['fresh','stale','missing','probe_error','chrome_unready'])
async def test_account_card_table_detail_share_runtime_state(client,db,monkeypatch,condition):
    import re
    from carpool.console import queries
    now=clock.now();monkeypatch.setattr(clock,'now',lambda:now)
    slot,aid=imported(db,now)
    db.write_now(lambda c:c.execute("UPDATE account_health SET state='ok',checked_at=?,next_due_at=? WHERE account_id=?",(now,now+300,aid)))
    if condition=='stale':
        db.write_now(lambda c:c.execute('UPDATE slot_snapshots SET last_synced_at=? WHERE slot_id=?',(now-900,slot)))
    elif condition=='missing':
        db.write_now(lambda c:c.execute("UPDATE accounts SET slot_id='missing-slot' WHERE account_id=?",(aid,)))
    elif condition=='probe_error':
        db.write_now(lambda c:c.execute("UPDATE slot_snapshots SET last_error='probe_error' WHERE slot_id=?",(slot,)))
    elif condition=='chrome_unready':
        db.write_now(lambda c:c.execute('UPDATE slot_snapshots SET chrome_ready=0 WHERE slot_id=?',(slot,)))
    expected='healthy' if condition=='fresh' else 'unknown'
    detail=db.read_now(lambda c:queries.account_on(c,aid,now))
    fleet=db.read_now(lambda c:queries.fleet_on(c,{},now))['rows'][0]
    assert detail['business_state']==fleet['business_state']=='healthy'
    assert detail['display_state']==fleet['display_state']==expected
    c,_=client
    for url in ('/console/fleet?view=account','/console/fleet?view=account&layout=table',f'/console/fleet/{aid}?fragment=1'):
        page=await c.get(url)
        assert page.status_code==200
        assert re.search(r'class="badge '+expected+r'(?: status-dot)?"',page.text)
        if expected=='unknown':
            assert 'badge healthy' not in page.text
            assert not re.search(r'class="badge unknown(?: status-dot)?">正常',page.text)
