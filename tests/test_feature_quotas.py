"""Approved fixed-seat quota contract. SQLite is the oracle, not UI labels."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
import pytest
from utils import feature_quotas as q

@pytest.fixture
def db(tmp_path):
    path=tmp_path/'quota.db'
    c=sqlite3.connect(path);q.migrate(c);c.commit();c.close()
    return path

def connection(path):
    c=sqlite3.connect(path,timeout=10);c.execute('BEGIN IMMEDIATE');return c

def initialize(path,total=20,n=3):
    with connection(path) as c:
        q.observe(c,'a','deep_research',total,10000,now=100)
        q.allocate(c,'a','deep_research',n,now=100)

def test_fixed_capacity_and_rounding(db):
    initialize(db)
    with connection(db) as c:
        assert [q.balance(c,'a','deep_research',i,now=100)['available'] for i in range(3)]==[7,7,6]
        q.observe(c,'a','deep_research',20,10000.7,now=110)
        q.allocate(c,'a','deep_research',3,now=110)
        assert sum(q.balance(c,'a','deep_research',i,now=110)['allocated'] for i in range(3))==20
        with pytest.raises(q.QuotaDenied):q.allocate(c,'a','deep_research',5,now=110)

def test_reservation_idempotency_and_owner_binding(db):
    initialize(db)
    with connection(db) as c:
        q.reserve(c,'r','a','deep_research',0,'u',now=101)
        q.reserve(c,'r','a','deep_research',0,'u',now=102)
        assert q.balance(c,'a','deep_research',0,now=102)['available']==6
        with pytest.raises(q.QuotaDenied):q.reserve(c,'r','a','deep_research',1,'v',now=102)
        q.settle(c,'r','u','consumed',now=103)
        q.settle(c,'r','u','consumed',now=104)
        with pytest.raises(q.QuotaDenied):q.settle(c,'r','u','released',now=105)
        assert q.balance(c,'a','deep_research',0,now=105)['consumed']==1

def test_cancel_unknown_keeps_reservation(db):
    initialize(db)
    with connection(db) as c:
        q.reserve(c,'r','a','deep_research',0,'u',now=101)
        q.settle(c,'r','u','reconciling',now=102)
        assert q.balance(c,'a','deep_research',0,now=900)['reserved']==1
        assert q.balance(c,'a','deep_research',0,now=900)['available']==6
        q.settle(c,'r','u','released',now=901)
        assert q.balance(c,'a','deep_research',0,now=901)['available']==7

def test_last_unit_parallel_no_overissue(db):
    initialize(db,1,1)
    def attempt(i):
        with connection(db) as c:
            try:q.reserve(c,str(i),'a','deep_research',0,'u',now=101);return True
            except q.QuotaDenied:return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt,range(16)))==1

def test_reset_requires_new_evidence_and_rotates_remainder(db):
    initialize(db)
    with connection(db) as c:
        with pytest.raises(q.QuotaDenied):q.reserve(c,'r','a','deep_research',0,'u',now=10001)
        q.observe(c,'a','deep_research',20,20000,now=10001)
        q.allocate(c,'a','deep_research',3,now=10001)
        assert [q.balance(c,'a','deep_research',i,now=10001)['available'] for i in range(3)]==[6,7,7]

def test_unknown_missing_and_malformed_never_zero(db):
    with connection(db) as c:
        assert q.balance(c,'a','deep_research',0,now=100)['status']=='unknown'
        for value in (None,True,-1,1.5):
            with pytest.raises(ValueError):q.observe(c,'a','deep_research',value,10000,now=100)
        with pytest.raises(q.QuotaDenied):q.reserve(c,'r','a','deep_research',0,'u',now=100)

def test_external_decrease_conservatively_limits_admission(db):
    initialize(db)
    with connection(db) as c:
        q.observe(c,'a','deep_research',1,10000,now=101)
        q.reserve(c,'r','a','deep_research',0,'u',now=102)
        with pytest.raises(q.QuotaDenied):q.reserve(c,'s','a','deep_research',1,'v',now=102)

def test_slots_survive_user_replacement(db):
    initialize(db)
    with connection(db) as c:
        assert q.bind_slot(c,'a','first',3)==0
        q.reserve(c,'r','a','deep_research',0,'first',now=101)
        q.settle(c,'r','first','consumed',now=102)
        q.release_slot(c,'a','first')
        assert q.bind_slot(c,'a','second',3)==0
        assert q.balance(c,'a','deep_research',0,now=103)['available']==6

def test_observation_parser_ignores_unknown_and_naive_dates():
    rows=q.parse_observations({'limits_progress':[
        {'feature_name':'deep_research','remaining':25,'reset_after':'2026-10-24T06:09:22+00:00'},
        {'feature_name':'image_gen','remaining':True,'reset_after':'2026-10-24T06:09:22+00:00'},
        {'feature_name':'work','remaining':100,'reset_after':'2026-10-24T06:09:22+00:00'},
        {'feature_name':'reason','remaining':10,'reset_after':'2026-10-24T06:09:22'}]})
    assert len(rows)==1 and rows[0][:2]==('deep_research',25)
    assert q.parse_observations({'message':{'limits_progress':[]}})==[]

def test_schema_does_not_commit_callers_transaction(db):
    c=connection(db)
    c.execute('CREATE TABLE sentinel(value INTEGER)');c.execute('INSERT INTO sentinel VALUES(1)')
    q.migrate(c);c.rollback()
    assert not c.execute("SELECT name FROM sqlite_master WHERE name='sentinel'").fetchone()
    c.close()

def test_new_observation_does_not_refill_consumed_share(db):
    initialize(db)
    with connection(db) as c:
        q.reserve(c,'r','a','deep_research',0,'u',now=101)
        q.settle(c,'r','u','consumed',now=102)
        q.observe(c,'a','deep_research',25,10000,now=103)
        q.allocate(c,'a','deep_research',3,now=103)
        assert q.balance(c,'a','deep_research',0,now=103)['available']==6

def test_ingestion_and_display_are_account_scoped(db,monkeypatch):
    from utils import feature_quota_service as service
    monkeypatch.setattr(service.store,'_connect',lambda:sqlite3.connect(db))
    with connection(db) as c:
        c.execute('CREATE TABLE accounts(account_id TEXT,token TEXT,real_email TEXT,refresh_info TEXT)')
        c.executemany('INSERT INTO accounts VALUES(?,?,?,?)',[('a','at','a@example.test','{}'),('b','bt','b@example.test','{}')])
    payload={'limits_progress':[{'feature_name':'deep_research','remaining':25,
                               'reset_after':'2026-10-24T06:09:22+00:00'}]}
    assert service.ingest('a',payload,now=100)
    assert service.account_view('b',now=100)==[]
    row=service.account_view('a',now=100)[0]
    assert row['remaining']==25 and row['status']=='measured'
    assert service.account_view('a',now=2000)[0]['status']=='stale'
    assert service.ingest('a',{'limits_progress':[]},now=2000) is False
    assert service.account_view('a',now=2000)[0]['remaining']==25

@pytest.mark.asyncio
async def test_concurrent_sync_coalesces_and_disconnect_does_not_cancel(db,monkeypatch):
    import asyncio
    from utils import feature_quota_service as service
    monkeypatch.setattr(service,'account_view',lambda aid:[])
    monkeypatch.setattr(service,'resource_key',lambda aid:'same-resource')
    started=asyncio.Event();release=asyncio.Event();calls=[]
    async def fetch(aid):
        calls.append(aid);started.set();await release.wait();return [{'remaining':25}]
    monkeypatch.setattr(service,'_fetch',fetch)
    a=asyncio.create_task(service.sync('a'));b=asyncio.create_task(service.sync('other-credential'))
    await started.wait();a.cancel()
    with pytest.raises(asyncio.CancelledError):await a
    release.set()
    assert await b==[{'remaining':25}]
    assert calls==['a']

def test_late_observation_does_not_overwrite_new_snapshot(db):
    initialize(db)
    with connection(db) as c:
        q.observe(c,'a','deep_research',10,10000,now=200)
        q.observe(c,'a','deep_research',20,10000,now=150)
        assert c.execute('SELECT remaining FROM feature_quota_snapshots').fetchone()[0]==10


def test_unfinished_old_cycle_still_reserves_upstream_inventory(db):
    initialize(db,2,1)
    with connection(db) as c:
        q.reserve(c,'old','a','deep_research',0,'u',now=101)
        q.observe(c,'a','deep_research',2,20000,now=10001)
        q.allocate(c,'a','deep_research',1,now=10001)
        assert q.balance(c,'a','deep_research',0,now=10001)['available']==1
        q.reserve(c,'new','a','deep_research',0,'u',now=10001)
        with pytest.raises(q.QuotaDenied):q.reserve(c,'another','a','deep_research',0,'u',now=10001)


def test_external_loss_reduces_only_unspent_shares_and_audits(db):
    initialize(db)
    with connection(db) as c:
        q.reserve(c,'r','a','deep_research',0,'u',now=101)
        q.settle(c,'r','u','consumed',now=102)
        q.observe(c,'a','deep_research',10,10000,now=103)
        q.reconcile_external(c,'a','deep_research',now=103)
        balances=[q.balance(c,'a','deep_research',i,now=103) for i in range(3)]
        assert sum(b['available'] for b in balances)==10
        assert balances[0]['consumed']==1
        assert max(b['available'] for b in balances)-min(b['available'] for b in balances)<=1
        assert c.execute('SELECT SUM(amount) FROM feature_quota_adjustments').fetchone()[0]==9
        q.reconcile_external(c,'a','deep_research',now=104)
        assert c.execute('SELECT COUNT(*) FROM feature_quota_adjustments').fetchone()[0]==1


def test_external_loss_waits_for_pending_and_postsettlement_snapshot(db):
    initialize(db)
    with connection(db) as c:
        q.reserve(c,'r','a','deep_research',0,'u',now=101)
        q.observe(c,'a','deep_research',19,10000,now=102)
        q.reconcile_external(c,'a','deep_research',now=102)
        assert c.execute('SELECT SUM(amount) FROM feature_quota_shares').fetchone()[0]==20
        q.settle(c,'r','u','consumed',now=103)
        q.reconcile_external(c,'a','deep_research',now=103)
        assert c.execute('SELECT SUM(amount) FROM feature_quota_shares').fetchone()[0]==20
        q.observe(c,'a','deep_research',19,10000,now=104)
        q.reconcile_external(c,'a','deep_research',now=104)
        assert c.execute('SELECT SUM(amount) FROM feature_quota_shares').fetchone()[0]==20


def test_account_transfer_cannot_refill_personal_remaining(db):
    initialize(db,9,3)
    with connection(db) as c:
        q.bind_slot(c,'a','u',3)
        q.reserve(c,'first','a','deep_research',0,'u',now=101)
        q.settle(c,'first','u','consumed',now=102)
        q.observe(c,'b','deep_research',30,12000,now=103)
        q.allocate(c,'b','deep_research',3,now=103)
        q.bind_slot(c,'b','u',3,now=103)
        assert q.balance(c,'b','deep_research',0,now=104)['available']==2
        q.reserve(c,'second','b','deep_research',0,'u',now=105)
        q.settle(c,'second','u','consumed',now=106)
        assert q.balance(c,'b','deep_research',0,now=107)['available']==1
        q.bind_slot(c,'a','u',3,now=108)
        assert q.balance(c,'a','deep_research',0,now=109)['available']==1
        q.reserve(c,'third','a','deep_research',0,'u',now=110)
        with pytest.raises(q.QuotaDenied):q.reserve(c,'fourth','a','deep_research',0,'u',now=111)


def test_released_origin_slot_still_limits_later_transfer(db):
    initialize(db,9,3)
    with connection(db) as c:
        q.bind_slot(c,'a','u',3,now=100)
        q.reserve(c,'first','a','deep_research',0,'u',now=101)
        q.settle(c,'first','u','consumed',now=102)
        q.release_slot(c,'a','u',now=103)
        q.observe(c,'b','deep_research',30,12000,now=104)
        q.allocate(c,'b','deep_research',3,now=104)
        q.bind_slot(c,'b','u',3,now=104)
        assert q.balance(c,'b','deep_research',0,now=105)['available']==2


def test_recovery_refunds_only_confirmed_dead_unsent_requests(db,monkeypatch):
    from utils import feature_quota_service as service
    initialize(db)
    monkeypatch.setattr(service.store,'_connect',lambda:sqlite3.connect(db))
    with connection(db) as c:
        for rid in ('unsent','sent','alive'):
            q.reserve(c,rid,'a','deep_research',0,'u',now=101)
            c.execute('INSERT INTO feature_quota_request_owners VALUES(?,?)',(rid,2 if rid=='alive' else 1))
        c.execute('INSERT INTO feature_quota_submissions VALUES(?,?)',('sent',102))
    def kill(pid,signal):
        if pid==1:raise ProcessLookupError()
    monkeypatch.setattr(service.os,'kill',kill)
    service.recover_dead_requests()
    with connection(db) as c:
        assert dict(c.execute('SELECT request_id,state FROM feature_quota_reservations'))=={'unsent':'released','sent':'reconciling','alive':'reserved'}


def test_projection_on_unavailable_storage_never_exposes_whole_car(monkeypatch):
    from types import SimpleNamespace
    from utils import feature_quota_service as service
    context=SimpleNamespace(is_trial=False,is_test=False,is_promotion=False,is_free=False,account_id='a',user_id='u',entitlement_id='e')
    def broken(aid):raise sqlite3.OperationalError('locked')
    monkeypatch.setattr(service,'allocate_formal',broken)
    payload={'limits_progress':[{'feature_name':'deep_research','remaining':25},{'feature_name':'image_gen','remaining':120}],'default_model_slug':'auto'}
    result=service.project_init(context,payload)
    assert result['limits_progress']==[{'feature_name':'image_gen','remaining':120}]
    assert result['default_model_slug']=='auto'


def test_credential_metadata_upgrade_preserves_resource_and_spend(db,monkeypatch):
    import json,base64
    from utils import feature_quota_service as service
    monkeypatch.setattr(service.store,'_connect',lambda:sqlite3.connect(db))
    with connection(db) as c:
        c.execute('CREATE TABLE accounts(account_id TEXT,token TEXT,real_email TEXT,refresh_info TEXT)')
        c.execute('INSERT INTO accounts VALUES(?,?,?,?)',('a','st','a@example.test','{}'))
    payload={'limits_progress':[{'feature_name':'deep_research','remaining':25,'reset_after':'2026-10-24T06:09:22+00:00'}]}
    service.ingest('a',payload,now=100)
    before=service.resource_key('a')
    claims={'https://api.openai.com/auth':{'chatgpt_account_id':'workspace','chatgpt_user_id':'member'}}
    at='a.'+base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')+'.c'
    with connection(db) as c:
        q.allocate(c,before,'deep_research',3,now=100)
        q.reserve(c,'r',before,'deep_research',0,'u',now=101)
        q.settle(c,'r','u','consumed',now=102)
        info=json.dumps({'credential_set':{'access_token':at}})
        c.execute('UPDATE accounts SET refresh_info=?,token=? WHERE account_id=?',(info,'rotated-st','a'))
        c.execute('INSERT INTO accounts VALUES(?,?,?,?)',('b','other-st','a@example.test',info))
    service.ingest('b',payload,now=103)
    assert service.resource_key('a')==service.resource_key('b')==before
    with connection(db) as c:
        assert q.balance(c,before,'deep_research',0,now=104)['consumed']==1


def test_malformed_feature_name_cannot_break_ordinary_initialization():
    assert q.parse_observations({'limits_progress':[{'feature_name':[], 'remaining':1,'reset_after':'2026-10-24T00:00:00Z'}]})==[]


@pytest.mark.parametrize('capacity',[1,3,5])
@pytest.mark.parametrize('total',[0,1,7,25,250])
def test_all_vehicle_sizes_preserve_integer_inventory(db,capacity,total):
    initialize(db,total,capacity)
    with connection(db) as c:
        shares=[q.balance(c,'a','deep_research',i,now=100)['available'] for i in range(capacity)]
        assert sum(shares)==total
        assert max(shares)-min(shares)<=1


@pytest.mark.asyncio
async def test_background_sync_failure_logs_and_continues_to_other_accounts(db,monkeypatch):
    from utils import feature_quota_service as service
    monkeypatch.setattr(service.store,'_connect',lambda:sqlite3.connect(db))
    with connection(db) as c:
        c.execute('CREATE TABLE entitlement_seats(account_id TEXT,released INTEGER)')
        c.executemany('INSERT INTO entitlement_seats VALUES(?,0)',[('a',),('b',)])
    monkeypatch.setattr(service,'resource_key',lambda aid:aid)
    monkeypatch.setattr(service,'allocate_formal',lambda aid:None)
    calls=[]
    async def sync(aid,**kwargs):
        calls.append(aid)
        if aid=='a':raise ValueError('upstream unavailable')
        return []
    monkeypatch.setattr(service,'sync',sync)
    await service.run_once()
    assert calls==['a','b']
