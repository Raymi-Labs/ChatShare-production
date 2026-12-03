"""Review 3 regressions at HTTP, transaction and worker boundaries; synthetic only."""
import json
import re
import sys
from types import ModuleType
import pytest
from carpool import accounts, chrome_imports as imports, chrome_worker as cw, clock
from carpool import serviceability, slot_observability as ss, slots
from carpool.console import batch
from tests.conftest import add_account, make_user
from tests.test_console_v2 import client
from tests.test_slot_onboarding import seed_slot, verified, bundle
from tests.test_slot_worker import worker


def imported(db, at):
    slot = seed_slot(db, at)
    draft = db.write_now(lambda c: imports.create_on(c, 'admin', 'sid', '', 'plus', slot, True, at))
    verified(db, draft, at)
    aid = db.write_now(lambda c: imports.commit_on(c, draft['id'], 'admin', 'sid', True, at))
    return slot, aid


def test_legacy_direct_account_keeps_serving_but_is_not_for_sale(db, at):
    """The slot requirement belongs to new sales, not to existing traffic.

    A pre-migration direct account is still a valid upstream identity. Marking
    it `eligible` for inventory is wrong; refusing its credentials is also
    wrong. Deployment of the slot requirement must not take existing seats down.
    """
    aid = add_account(db, account_id='direct-legacy', at=at)
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET slot_id='', egress_id=NULL, slot_state='' WHERE account_id=?",
        (aid,),
    ))
    assert db.read_now(lambda c: serviceability.serviceable_on(c, aid)) is not None
    assert db.read_now(lambda c: accounts.credentials_for_on(c, aid)) is not None
    assert db.read_now(lambda c: serviceability.get_on(c, aid)) is None
    assert all(r['account_id'] != aid for r in db.read_now(serviceability.inventory_on))


@pytest.mark.parametrize('entry,value', [('config','pro'), ('tier','pro'), ('egress','socks5h'), ('egress','http')])
async def test_http_admin_cannot_bypass_verified_binding(client, db, entry, value):
    at = clock.now()
    slot, aid = imported(db, at)
    before = dict(db.read_now(lambda c: accounts.get_on(c, aid)))
    c, _ = client
    page = await c.get('/console/fleet')
    csrf = re.search(r'data-csrf="([^"]+)"', page.text)[1]
    if entry == 'config':
        result = await c.post('/console/fleet/' + aid + '/config', data={
            '_csrf':csrf, 'revision':before['revision'], 'tier':'pro', 'purpose':'paid'}, headers={'Origin':'http://test'})
        assert result.status_code == 409
    else:
        if entry == 'egress':
            db.write_now(lambda conn: conn.execute("INSERT INTO egress(egress_id,url,state,created_at) VALUES ('other',?,'active',?)", (value+'://other.test:1080',at)))
            value = 'other'
        result = await c.post('/console/fleet/batch', json={'_csrf':csrf, 'action':entry, 'value':value,
            'rows':[{'account_id':aid,'revision':before['revision']}], 'confirmed_count':1}, headers={'Origin':'http://test'})
        assert result.status_code == 303
        await batch.once(db, 'worker')
        assert db.read_now(lambda conn: conn.execute("SELECT state FROM job_items WHERE job_id=?", (result.headers['location'].rsplit('/',1)[1],)).fetchone()[0]) == 'failed'
    assert dict(db.read_now(lambda conn: accounts.get_on(conn, aid))) == before
    assert db.read_now(lambda conn: accounts.credentials_for_on(conn, aid)) is not None
    assert all(r['tier'] != 'pro' for r in db.read_now(serviceability.inventory_on))


def test_chrome_job_deadline_discards_proof_and_next_sync_runs(db, at, monkeypatch):
    import asyncio
    monkeypatch.setattr(clock, 'now', lambda: at)
    slot = seed_slot(db, at)
    draft = db.write_now(lambda c: imports.create_on(c, 'admin', 'sid', '', 'plus', slot, True, at))
    db.write_now(lambda c: c.execute("UPDATE chrome_imports SET state='validating',bundle_json=? WHERE id=?",
                                    (json.dumps(bundle()), draft['id'])))
    key = db.write_now(lambda c: ss.enqueue_on(c, 'chrome.validate', draft['id'], 'admin', at))
    job = db.write_now(lambda c: ss.claim_on(c, at))
    job['lease_until'] = at + .1
    db.write_now(lambda c: c.execute('UPDATE jobs SET lease_until=? WHERE job_id=?', (at + .1, key)))
    closed = []
    module = ModuleType('mirror.import_validation')
    async def validate(*args):
        db.write_now(lambda c: c.execute('UPDATE jobs SET lease_until=0,cancel_requested=1 WHERE job_id=?', (key,)))
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    module.validate = validate
    monkeypatch.setitem(sys.modules, 'mirror.import_validation', module)
    monkeypatch.setattr(cw.chrome_transport, 'route', lambda *a: {'timezone':'America/New_York'})
    monkeypatch.setattr(cw.chrome_transport, 'runtime_ready', lambda *a: False)
    cw.execute(db, {}, job)
    assert closed == [True]
    assert db.read_now(lambda c: c.execute('SELECT verified_json FROM chrome_imports').fetchone()[0]) == ''
    assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM account_credentials').fetchone()[0]) == 0
    next_key = db.write_now(lambda c: ss.enqueue_on(c, 'slot.sync', slot, 'admin', at))
    next_job = db.write_now(lambda c: ss.claim_on(c, at))
    assert next_job['job_id'] == next_key
    def panel(config, path):
        if path.endswith('fleet-status'): return {'items':[{'id':slot}]}
        if path.endswith('proxies'): return {'proxies':[{'id':'azure','host':'proxy.test','port':1080,'scheme':'socks5','username':'fixture','password':'fixture'}]}
        if path.endswith('quota'): return {'accounts':[]}
        return {'vm':{'id':slot,'status':'running','schedulable':True,'proxy_id':'azure'}}
    monkeypatch.setitem(cw.sync.__kwdefaults__, 'read_panel', panel)
    cw.execute(db, {}, next_job)
    assert db.read_now(lambda c: c.execute('SELECT state FROM jobs WHERE job_id=?', (next_key,)).fetchone()[0]) == 'done'


def test_access_token_alone_is_not_a_supported_sale_credential(db):
    add_account(db, 'a')
    db.write_now(lambda c: c.execute("UPDATE account_credentials SET session_token='',jar='{}',access_token='synthetic-access'"))
    assert db.read_now(serviceability.inventory_on) == []
    assert db.read_now(lambda c: accounts.credentials_for_on(c, 'a')) is None


def test_admin_vm_reservation_does_not_block_another_vm(db, at):
    slot, aid = imported(db, at)
    draft = db.write_now(lambda c: imports.create_on(c, 'admin', 'sid', aid, 'plus', slot, True, at))
    db.write_now(lambda c: c.execute("UPDATE chrome_imports SET state='browser' WHERE id=?", (draft['id'],)))
    add_account(db, 'other')
    db.write_now(lambda c: c.execute("UPDATE accounts SET slot_id='other-vm' WHERE account_id='other'"))
    db.write_now(lambda c: slots.enqueue_on(c, aid, 'export', at=at))
    db.write_now(lambda c: slots.enqueue_on(c, 'other', 'export', at=at))
    available = db.write_now(lambda c: slots.claim_next_on(c, at))
    assert available['account_id'] == 'other'
    assert db.read_now(lambda c: c.execute('SELECT state FROM slot_jobs WHERE account_id=?', (aid,)).fetchone()[0]) == 'queued'


@pytest.mark.parametrize('plan_matches', [False, True])
def test_wizard_tier_change_requires_upstream_proof_and_current_version(db, at, monkeypatch, plan_matches):
    monkeypatch.setattr(clock, 'now', lambda: at)
    slot, aid = imported(db, at)
    db.write_now(lambda c: c.execute("UPDATE slot_snapshots SET tiers='[\"plus\",\"pro\"]' WHERE slot_id=?", (slot,)))
    before = dict(db.read_now(lambda c: accounts.get_on(c, aid)))
    draft = db.write_now(lambda c: imports.create_on(c, 'admin', 'sid', aid, 'pro', slot, True, at))
    db.write_now(lambda c: c.execute("UPDATE chrome_imports SET state='validating',bundle_json=? WHERE id=?",
                                    (json.dumps(bundle()), draft['id'])))
    db.write_now(lambda c: ss.enqueue_on(c, 'chrome.validate', draft['id'], 'admin', at))
    job = db.write_now(lambda c: ss.claim_on(c, at))
    validator = ModuleType('mirror.import_validation')
    async def validate(data, profile, jar, proxy, expected_id, tier, ip, *, expected_email):
        assert expected_email == before["upstream_email"]
        assert expected_id == aid and tier == 'pro'
        if not plan_matches: raise ValueError('plan_mismatch')
        return {'profile':profile,'jar':jar,'exit_ip':ip,
                'identity':{'account_id':aid,'email':expected_email,'plan':'pro'}}
    validator.validate = validate
    monkeypatch.setitem(sys.modules, 'mirror.import_validation', validator)
    monkeypatch.setattr(cw.chrome_transport, 'route', lambda *a: {
        'timezone':'America/New_York','base_url':'https://runtime.test'})
    cw.execute(db, {}, job)
    if plan_matches:
        db.write_now(lambda c: imports.commit_on(c, draft['id'], 'admin', 'sid', True, at))
        after = db.read_now(lambda c: accounts.get_on(c, aid))
        assert after['tier'] == 'pro' and after['binding_revision'] == before['binding_revision'] + 1
        assert db.read_now(lambda c: accounts.credentials_for_on(c, aid))['version'] == 2
        assert [r['tier'] for r in db.read_now(serviceability.inventory_on)] == ['pro']
    else:
        with pytest.raises(ValueError):
            db.write_now(lambda c: imports.commit_on(c, draft['id'], 'admin', 'sid', True, at))
        assert dict(db.read_now(lambda c: accounts.get_on(c, aid))) == before
        assert [r['tier'] for r in db.read_now(serviceability.inventory_on)] == ['plus']


@pytest.mark.parametrize('late', [False, True])
def test_profile_ownership_checked_before_open(db, at, monkeypatch, late):
    monkeypatch.setattr(clock, 'now', lambda: at)
    slot = seed_slot(db, at)
    aid = next(iter(imports.MAPPING)) + '-fixture'
    add_account(db, aid)
    add_account(db, 'other')
    db.write_now(lambda c: c.execute("UPDATE accounts SET slot_id='',egress_id=NULL WHERE account_id=?", (aid,)))
    def occupy(c): c.execute("UPDATE accounts SET slot_id=?,slot_webchat_id='plus-01' WHERE account_id='other'", (slot,))
    if not late:
        db.write_now(occupy)
        with pytest.raises(ValueError, match='profile_owned'):
            db.write_now(lambda c: imports.create_on(c,'admin','sid',aid,'plus',slot,True,at))
        return
    draft = db.write_now(lambda c: imports.create_on(c,'admin','sid',aid,'plus',slot,True,at))
    db.write_now(occupy)
    db.write_now(lambda c: imports.queue_on(c,draft['id'],'admin','sid','open',at))
    job = db.write_now(lambda c: ss.claim_on(c,at))
    calls = []
    async def request(*args, **kwargs): calls.append(1); return {'session_id':'a'*32}
    monkeypatch.setattr(cw.chrome_transport, 'route', lambda *a: {'timezone':'America/New_York'})
    monkeypatch.setattr(cw.chrome_transport, 'runtime_ready', lambda *a: False)
    monkeypatch.setattr(cw.chrome_transport, 'request', request)
    cw.execute(db, {}, job)
    assert calls == []
    with pytest.raises(ValueError):
        db.write_now(lambda c: imports.issue_vnc_on(c,draft['id'],'admin','sid',at))


@pytest.mark.parametrize('column,value,reason', [('state','paused','暂停'), ('url','http://test','协议'),
    ('exit_ip','192.0.2.9','IP 漂移'), ('timezone','UTC','时区漂移')])
def test_selector_matches_admission_without_n_plus_one(db, at, column, value, reason):
    slot = seed_slot(db, at)
    db.write_now(lambda c: c.execute('UPDATE egress SET '+column+'=?', (value,)))
    statements = []
    conn = db._connect()
    conn.set_trace_callback(statements.append)
    rows = ss.list_on(conn, {}, at)
    conn.set_trace_callback(None)
    assert len(statements) <= 2
    assert not rows[0]['available'] and reason in rows[0]['blocked_reason']
    with pytest.raises(ValueError):
        db.read_now(lambda c: imports.require_slot_on(c,slot,'plus',at))


def test_proxy_timezone_sort_filter_and_empty_order(db, at):
    for slot in ('a','b','c'): seed_slot(db,at,slot)
    db.write_now(lambda c: c.execute("UPDATE slot_snapshots SET timezone='UTC',proxy_timezone='America/New_York' WHERE slot_id='a'"))
    db.write_now(lambda c: c.execute("UPDATE slot_snapshots SET timezone='Europe/London',proxy_timezone='Asia/Tokyo' WHERE slot_id='b'"))
    db.write_now(lambda c: c.execute("UPDATE slot_snapshots SET proxy_timezone='' WHERE slot_id='c'"))
    assert [r['slot_id'] for r in db.read_now(lambda c:ss.list_on(c,{'sort':'timezone'},at))] == ['a','b','c']
    assert [r['slot_id'] for r in db.read_now(lambda c:ss.list_on(c,{'sort':'timezone','timezone':'Asia/Tokyo','tier':'plus'},at))] == ['b']


@pytest.mark.parametrize('old_fails,new_fails', [(False,True),(True,False)])
def test_observation_generation_fences_success_and_failure(db, at, old_fails, new_fails):
    slot = seed_slot(db,at)
    old = db.write_now(lambda c:ss.begin_on(c,'all'))
    newer = db.write_now(lambda c:ss.begin_on(c,slot))
    data = ss.normalize({'id':slot,'status':'running','schedulable':True})
    def write(c,generation,fails):
        if fails: ss.fail_on(c,slot,'new_failure',at,generation=generation)
        else: ss.save_on(c,data,at,generation=generation)
    db.write_now(lambda c:write(c,newer,new_fails))
    with pytest.raises(ValueError,match='observation_superseded'):
        db.write_now(lambda c:write(c,old,old_fails))
    row = db.read_now(lambda c:c.execute('SELECT * FROM slot_snapshots').fetchone())
    assert bool(row['last_error']) == new_fails


@pytest.mark.parametrize('kind', ['slot.sync','slot.probe'])
@pytest.mark.parametrize('mode', ['cancel','expire'])
def test_invalidated_host_jobs_do_not_publish(db, at, monkeypatch, kind, mode):
    monkeypatch.setattr(clock,'now',lambda:at)
    slot = seed_slot(db,at-1)
    db.write_now(lambda c:ss.enqueue_on(c,kind,slot,'admin',at))
    job = db.write_now(lambda c:ss.claim_on(c,at))
    def invalidate():
        sql = 'UPDATE jobs SET cancel_requested=1' if mode=='cancel' else 'UPDATE jobs SET lease_until=0'
        db.write_now(lambda c:c.execute(sql))
    def probe(_): invalidate(); return {'exit_ip':'192.0.2.8','timezone':'America/New_York'}
    def panel(*args): invalidate(); return {'items':[]}
    monkeypatch.setattr(cw,'probe_egress',probe)
    monkeypatch.setitem(cw.sync.__kwdefaults__, 'read_panel', panel)
    cw.execute(db,{'slot_routes':{slot:{'relay_socks':'socks5h://relay.test:1080'}}},job)
    assert db.read_now(lambda c:c.execute('SELECT last_synced_at FROM slot_snapshots').fetchone()[0]) == at-1
    assert db.read_now(lambda c:c.execute('SELECT probed_at FROM egress').fetchone()[0]) == 0
    assert db.read_now(lambda c:c.execute('SELECT state FROM jobs').fetchone()[0]) == 'running'


def export_setup(db, at):
    slot, aid = imported(db,at)
    db.write_now(lambda c:slots.enqueue_on(c,aid,'export',at=at))
    job = db.write_now(lambda c:slots.claim_next_on(c,at))
    payload = bundle(); payload['user_agent'] = payload['client_profile']['user_agent']
    return slot, aid, job, payload


@pytest.mark.parametrize('change', ['revision','route','paused','credential','lease','none'])
def test_auto_export_cas_and_transaction_time(db, at, monkeypatch, change):
    monkeypatch.setattr(clock,'now',lambda:at)
    slot, aid, job, payload = export_setup(db,at)
    module = ModuleType('mirror.import_validation')
    async def validate(data, profile, jar, *args):
        if change=='revision': db.write_now(lambda c:c.execute('UPDATE slot_snapshots SET revision=revision+1'))
        if change=='route': db.write_now(lambda c:c.execute("UPDATE slot_snapshots SET egress_id='other'"))
        if change=='paused': db.write_now(lambda c:c.execute("UPDATE egress SET state='paused'"))
        if change=='credential': db.write_now(lambda c:accounts.put_credentials_on(c,aid,session_token='newer-fixture'))
        if change=='lease': monkeypatch.setattr(clock,'now',lambda:at+301)
        return {'jar':jar}
    module.validate=validate; monkeypatch.setitem(sys.modules,'mirror.import_validation',module)
    facts = db.read_now(lambda c:worker.export_facts_on(c,job))
    if change=='none':
        assert worker.apply_export(db,{},job,payload,'g-slot','America/New_York',facts)==2
    else:
        with pytest.raises((RuntimeError,ValueError)):
            worker.apply_export(db,{},job,payload,'g-slot','America/New_York',facts)
    latest = db.read_now(lambda c:c.execute('SELECT MAX(version) FROM account_credentials').fetchone()[0])
    assert latest == (2 if change in ('none','credential') else 1)


def test_expired_export_never_captures(db,at,monkeypatch):
    monkeypatch.setattr(clock,'now',lambda:at)
    slot, aid, job, payload = export_setup(db,at)
    db.write_now(lambda c:c.execute('UPDATE slot_jobs SET lease_until=0'))
    async def forbidden(*a,**kw): pytest.fail('expired job started capture')
    monkeypatch.setattr(worker.chrome_transport,'request',forbidden)
    worker.run_job(db,{},job)
    assert db.read_now(lambda c:c.execute('SELECT MAX(version) FROM account_credentials').fetchone()[0]) == 1


@pytest.mark.parametrize('reason', ['chrome_service_http_409', 'profile_busy'])
def test_runtime_busy_defers_without_breaking_account(db,at,monkeypatch,reason):
    monkeypatch.setattr(clock,'now',lambda:at)
    slot, aid, job, payload = export_setup(db,at)
    async def busy(*a,**kw): raise ValueError(reason)
    monkeypatch.setattr(worker.chrome_transport,'route',lambda *a:{})
    monkeypatch.setattr(worker.chrome_transport,'request',busy)
    worker.run_job(db,{},job)
    busy = reason == 'profile_busy'
    assert db.read_now(lambda c:c.execute('SELECT state FROM slot_jobs').fetchone()[0]) == ('queued' if busy else 'failed')
    assert db.read_now(lambda c:accounts.get_on(c,aid)['slot_state']) == ('ready' if busy else 'recovery_failed')
    assert db.read_now(lambda c:slots.last_export_at_on(c,aid)) == 0
    assert (db.write_now(lambda c:slots.claim_next_on(c,at+16)) is not None) == busy
    assert db.read_now(lambda c:serviceability.serviceable_on(c,aid)) is not None


@pytest.mark.parametrize('jar', [{'oai-did':'device'}, {'__Secure-next-auth.session-token':''},
    {'__Secure-next-auth.session-token.1':'gap'}, 'not-json'])
def test_non_session_material_never_sells_and_paid_reservation_settles(db,at,jar,monkeypatch):
    from carpool import offers, orders
    monkeypatch.setattr(clock, 'now', lambda: at)
    imported(db, at); user=make_user(db)
    db.write_now(offers.sync_on)
    order=db.write_now(lambda c:orders.create_on(c,user,'plus-5-7d',at))
    db.write_now(lambda c:c.execute('UPDATE account_credentials SET session_token=?,jar=?', ('',jar if isinstance(jar,str) else json.dumps(jar))))
    assert db.read_now(serviceability.inventory_on)==[]
    assert db.read_now(lambda c:accounts.credentials_for_on(c,'a')) is None
    result=db.write_now(lambda c:orders.pay_on(c,order.order_id,'payment-fixture',order.amount_minor,at+1))
    assert result.status=='closed'
    assert db.read_now(lambda c:c.execute('SELECT state FROM payment_settlements').fetchone()[0])=='refund_required'


@pytest.mark.parametrize('source',['','linux-chrome'])
def test_rebinding_requires_credentials_for_current_binding(db,at,source,monkeypatch):
    monkeypatch.setattr(clock, "now", lambda: at)
    add_account(db,'a')
    db.write_now(lambda c:c.execute('UPDATE accounts SET client_profile_source=?', (source,)))
    db.write_now(lambda c:slots.set_slot_on(c,'a','new-vm','https://runtime.test','main','','admin',at))
    assert db.read_now(serviceability.inventory_on)==[]
    db.write_now(lambda c:c.execute("UPDATE accounts SET slot_state='ready'"))
    assert db.read_now(serviceability.inventory_on)==[]
    seed_slot(db, at, 'new-vm')
    draft = db.write_now(lambda c: imports.create_on(c, 'admin', 'sid', 'a', 'plus', 'new-vm', True, at, 'plus-01'))
    verified(db, draft, at, account='a')
    db.write_now(lambda c: imports.commit_on(c, draft['id'], 'admin', 'sid', True, at))
    assert [r['account_id'] for r in db.read_now(serviceability.inventory_on)] == ['a']


def test_sync_completion_order_cannot_revert_new_failure(db, at, monkeypatch):
    monkeypatch.setattr(clock,'now',lambda:at)
    slot = seed_slot(db,at-1)
    cfg = {'slot_routes':{slot:{'relay_socks':'socks5h://relay.test:1080','tiers':['plus']}}}
    def panel(config,path):
        if path.endswith('fleet-status'): return {'items':[{'id':slot}]}
        if path.endswith('proxies'): return {'proxies':[{'id':'azure','host':'proxy.test','port':1080,'scheme':'socks5','username':'fixture','password':'fixture'}]}
        if path.endswith('quota'): return {'accounts':[]}
        # A is waiting for its detail. A newer probe owns this slot and fails.
        generation = db.write_now(lambda c:ss.begin_on(c,slot))
        db.write_now(lambda c:ss.fail_on(c,slot,'egress_probe_failed',at+1,generation=generation))
        return {'vm':{'id':slot,'status':'running','schedulable':True,'proxy_id':'azure'}}
    with pytest.raises(ValueError,match='observation_superseded'):
        cw.sync(db,cfg,'all',read_panel=panel)
    row = db.read_now(lambda c:c.execute('SELECT * FROM slot_snapshots').fetchone())
    assert row['last_error']=='egress_probe_failed' and row['last_synced_at']==at-1


def test_write_lock_delay_rechecks_lease_inside_export_transaction(db,at,monkeypatch):
    monkeypatch.setattr(clock,'now',lambda:at)
    slot, aid, job, payload = export_setup(db,at)
    module = ModuleType('mirror.import_validation')
    async def validate(data,profile,jar,*args): return {'jar':jar}
    module.validate=validate; monkeypatch.setitem(sys.modules,'mirror.import_validation',module)
    original = db.write_now
    def delayed(fn):
        monkeypatch.setattr(clock,'now',lambda:at+301)
        return original(fn)
    monkeypatch.setattr(db,'write_now',delayed)
    with pytest.raises(RuntimeError,match='export_job_expired'):
        worker.apply_export(db,{},job,payload,'g-slot','America/New_York')
    assert db.read_now(lambda c:c.execute('SELECT MAX(version) FROM account_credentials').fetchone()[0])==1


def test_busy_runtime_route_then_close_allows_single_recovery(db,at,monkeypatch,tmp_path):
    import asyncio
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace
    import httpx
    root=Path(__file__).resolve().parents[2]/'deploy/linux-chrome'
    monkeypatch.syspath_prepend(str(root))
    spec=importlib.util.spec_from_file_location('review3_runtime',root/'service.py')
    runtime_module=importlib.util.module_from_spec(spec); spec.loader.exec_module(runtime_module)
    app=runtime_module.create_app({'profiles_dir':str(tmp_path/'profiles'),'api_key':'fixture-key'})
    endpoint=next(r.endpoint for r in app.routes if r.path=='/sessions')
    runtime=next(c.cell_contents for c in endpoint.__closure__ if isinstance(c.cell_contents,runtime_module.Runtime))
    monkeypatch.setattr(clock,'now',lambda:at)
    monkeypatch.setattr(runtime_module.time,'time',lambda:at)
    slot,aid,job,payload=export_setup(db,at)
    class Process:
        code=None
        def poll(self): return self.code
        def terminate(self): self.code=0
        def wait(self): return self.code
    runtime.current={'session_id':'admin','expires_at':at+100}
    runtime.processes=[Process() for _ in range(4)]
    real_client=httpx.AsyncClient
    monkeypatch.setattr(cw.chrome_transport,'route',lambda *a:{'base_url':'http://runtime.test','api_key':'fixture-key'})
    monkeypatch.setattr(cw.chrome_transport.httpx,'AsyncClient',lambda **kw:real_client(**kw,transport=httpx.ASGITransport(app=app)))
    module=ModuleType('mirror.import_validation')
    async def validate(data,profile,jar,*args): return {'jar':jar}
    module.validate=validate; monkeypatch.setitem(sys.modules,'mirror.import_validation',module)
    try:
        worker.run_job(db,{},job)
        assert db.read_now(lambda c:c.execute('SELECT state FROM slot_jobs').fetchone()[0])=='queued'
        assert db.read_now(lambda c:accounts.get_on(c,aid)['slot_state'])=='ready'
        async def close():
            async with real_client(transport=httpx.ASGITransport(app=app),base_url='http://runtime.test') as client:
                assert (await client.post('/sessions/admin/close',headers={'Authorization':'Bearer fixture-key'})).status_code==200
        asyncio.run(close())
        async def open_session(data): runtime.current={'session_id':'auto','expires_at':at+100}; return runtime.current
        async def export(): return payload
        monkeypatch.setattr(runtime,'open',open_session)
        monkeypatch.setattr(runtime,'export',export)
        monkeypatch.setattr(clock,'now',lambda:at+16)
        next_job=db.write_now(lambda c:slots.claim_next_on(c,at+16))
        worker.run_job(db,{},next_job)
        assert db.read_now(lambda c:c.execute('SELECT state FROM slot_jobs').fetchone()[0])=='done'
        assert db.read_now(lambda c:c.execute('SELECT MAX(version) FROM account_credentials').fetchone()[0])==2
        assert runtime.current is None
    finally:
        asyncio.run(runtime.close()); runtime.instance_lock.close()
