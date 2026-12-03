import pytest
from mirror_control import public_slots as slots

from tests.seed import seed_slot


@pytest.mark.parametrize('text', ['socks5://user:pass@8.8.8.8:1080','8.8.8.8:1080','socks5h://u:p%40ss@[2606:4700:4700::1111]:1080'])
def test_proxy_formats(text):
    result=slots.parse_proxy(text)
    assert result.startswith('socks5h://')

@pytest.mark.parametrize('text', ['http://8.8.8.8:80','socks5://127.0.0.1:1080','socks5://169.254.169.254:80','8.8.8.8:1080:user:password','socks5://u@8.8.8.8:1080'])
def test_proxy_invalid(text):
    with pytest.raises(ValueError): slots.parse_proxy(text)

def test_create_idempotent_and_pause_restore(db, at):
    row= db.write_now(lambda c: slots.create_on(c,'operator','request-key-'+'a'*24,'测试槽',['plus'],False,'socks5://u:p@8.8.8.8:1080',at))
    again=db.write_now(lambda c: slots.create_on(c,'operator','request-key-'+'a'*24,'测试槽',['plus'],False,'socks5://u:p@8.8.8.8:1080',at))
    assert row['slot_id']==again['slot_id']
    assert row['state']=='provisioning'
    assert 'u:p' not in str(slots.public(row))

def test_existing_slots_adopt_without_mutation(db,at):
    seed_slot(db,at,'vm-plus-pool-1')
    before=db.read_now(lambda c:dict(c.execute('SELECT * FROM slot_snapshots').fetchone()))
    db.write_now(lambda c: slots.adopt_on(c,at))
    assert db.read_now(lambda c:dict(c.execute('SELECT * FROM slot_snapshots').fetchone()))==before
    assert db.read_now(lambda c:slots.get_on(c,'vm-plus-pool-1'))['source']=='existing'

def test_nonempty_delete_and_tier_change_are_rejected(db,at):
    from tests.conftest import add_account
    seed_slot(db,at,'vm-plus-pool-1');add_account(db,'fixture',at=at)
    db.write_now(lambda c:c.execute("UPDATE accounts SET slot_id='vm-plus-pool-1' WHERE account_id='fixture'"))
    db.write_now(lambda c:slots.adopt_on(c,at))
    for action,form,reason in [('delete',{'confirmed':'yes'},'slot_not_empty'),('settings',{'name':'new','tiers':['pro']},'tier_in_use')]:
        with pytest.raises(ValueError,match=reason):
            db.write_now(lambda c:slots.change_on(c,'vm-plus-pool-1','admin','key-'+'x'*24,1,action,form,at))

def test_pause_preserves_manual_pause_and_releases_local_access(db,at):
    from tests.conftest import add_account
    seed_slot(db,at,'vm-plus-pool-1')
    for aid,status in [('on','active'),('off','paused')]:
        add_account(db,aid,at=at)
        db.write_now(lambda c:c.execute('UPDATE accounts SET slot_id=?,status=? WHERE account_id=?',('vm-plus-pool-1',status,aid)))
    db.write_now(lambda c:slots.adopt_on(c,at))
    db.write_now(lambda c:slots.change_on(c,'vm-plus-pool-1','admin','key-'+'x'*24,1,'pause',{'confirmed':'yes'},at))
    assert db.read_now(lambda c:[tuple(r) for r in c.execute('SELECT account_id,prior_status FROM public_slot_paused_accounts ORDER BY account_id')])==[('off','paused'),('on','active')]
    assert db.read_now(lambda c:c.execute("SELECT COUNT(*) FROM accounts WHERE status='active'").fetchone()[0])==0

async def test_slot_page_and_mutation_auth(db,at):
    from httpx import ASGITransport, AsyncClient
    from mirror_control import admins, clock, csrf
    from mirror_control.web import build
    with clock.frozen(at):
        seed_slot(db,at,'vm-plus-pool-1');db.write_now(lambda c:slots.adopt_on(c,at));db.write_now(lambda c:admins.create_on(c,'operator','synthetic-password'))
        app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            assert (await client.get('/admin/slots')).status_code==401
            await client.post('/admin/login',headers={'origin':'https://public.test'},data={'username':'operator','password':'synthetic-password'})
            page=await client.get('/admin/slots?slot=vm-plus-pool-1')
            assert page.status_code==200 and '槽内账号' in page.text
            assert 'NEVER_RENDER_PROXY_SECRET' not in page.text
            assert (await client.post('/admin/slots',data={})).status_code==403
            data={'csrf_token':csrf.token_for(client.cookies[admins.COOKIE]),'name':'test','tiers':'plus','proxy_url':'socks5://u:private-password@8.8.8.8:1080','request_key':'x'*24}
            result=await client.post('/admin/slots',headers={'origin':'https://public.test'},data=data)
            assert result.status_code==303
            view=await client.get(result.headers['location'])
            assert view.status_code==200 and 'private-password' not in view.text

def test_proxy_pin_rejects_mixed_private_dns(monkeypatch):
    import socket

    from mirror_control.public_slot_worker import pin_proxy
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**k:[(2,1,6,'',('8.8.8.8',1080)),(2,1,6,'',('127.0.0.1',1080))])
    with pytest.raises(ValueError,match='proxy_address_forbidden'):pin_proxy('socks5://proxy.example.test:1080')


def test_managed_only_sync_is_scoped_and_never_requests_panel(db, at, monkeypatch):
    from mirror_control import chrome_worker
    from mirror_control import public_slot_worker as worker

    a, b = ['pb-slot-' + x * 16 for x in ('a', 'b')]
    for sid in (a, b):
        seed_slot(db, at, sid)
    db.write_now(lambda c: slots.adopt_on(c, at))
    db.write_now(lambda c: c.execute(
        "UPDATE public_slots SET source='managed',proxy_trusted=0"))
    observed = []
    monkeypatch.setattr(worker.chrome_transport, 'route',
                        lambda sid, _: observed.append(sid) or {})
    monkeypatch.setattr(worker.chrome_transport, 'runtime_ready', lambda _: False)

    def panel(*args):
        pytest.fail('managed-only mode contacted panel')

    config = {'managed_only': True, 'slot_routes': {a: {}}}
    chrome_worker.sync(db, config, read_panel=panel)
    assert observed == [a]
    chrome_worker.probe(db, config, a)
    assert observed == [a, a]
    db.write_now(lambda c: c.execute(
        'UPDATE public_slots SET proxy_trusted=1 WHERE slot_id=?', (a,)))
    with pytest.raises(ValueError, match='managed_slot_uses_legacy_relay'):
        chrome_worker.sync(db, config, read_panel=panel)
    with pytest.raises(chrome_worker.PanelError, match='managed_slot_not_configured'):
        chrome_worker.sync(db, config, b, read_panel=panel)
    with pytest.raises(chrome_worker.PanelError, match='managed_slot_not_configured'):
        chrome_worker.probe(db, config, b)
    assert observed == [a, a]

def test_managed_settings_survive_snapshot_sync(db,at):
    seed_slot(db,at,'vm-plus-pool-1');db.write_now(lambda c:slots.adopt_on(c,at))
    db.write_now(lambda c:c.execute("UPDATE public_slots SET name='管理员名称',tiers='[\"plus\",\"pro\"]',state='paused' WHERE slot_id='vm-plus-pool-1'"))
    seed_slot(db,at+1,'vm-plus-pool-1')
    row=db.read_now(lambda c:c.execute('SELECT name,tiers,schedulable FROM slot_snapshots').fetchone())
    assert row['name']=='管理员名称' and 'pro' in row['tiers'] and row['schedulable']==0

def test_management_worker_failure_is_visible_and_clears_secret(db,at,monkeypatch):
    from mirror_control import chrome_worker, clock
    from mirror_control import public_slot_worker as worker
    from mirror_control import slot_observability as snap
    with clock.frozen(at):
        row=db.write_now(lambda c:slots.create_on(c,'admin','key-'+'x'*24,'测试',['plus'],False,'8.8.8.8:1080',at))
        job=db.write_now(lambda c:snap.claim_on(c,at,kinds=('slot.manage',)))
        monkeypatch.setattr(worker,'pin_proxy',lambda x:x)
        monkeypatch.setattr(chrome_worker,'probe_egress',lambda x:(_ for _ in ()).throw(ValueError('egress_probe_failed')))
        chrome_worker.execute(db,{},job)
        assert db.read_now(lambda c:slots.get_on(c,row['slot_id']))['state']=='failed'
        op=db.read_now(lambda c:c.execute('SELECT state,payload,error FROM public_slot_operations').fetchone())
        assert tuple(op)==('failed','{}','egress_probe_failed')


def test_application_migrates_before_slot_adoption(tmp_path):
    from fastapi.testclient import TestClient
    from mirror_control.db import Db
    from mirror_control.web import build
    db=Db(tmp_path/'new.sqlite3')
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
    with TestClient(app) as client:
        assert client.get('/admin/login').status_code==200
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM public_slots').fetchone()[0])==0
    db.close()

def test_existing_proxy_reference_does_not_expose_secret(db,at):
    seed_slot(db,at,'vm-plus-pool-1')
    row=db.write_now(lambda c:slots.create_on(c,'admin','x'*24,'trusted',['pro'],True,'',at,'g-slot'))
    assert row['proxy_trusted']==1
    assert 'proxy_url' not in slots.public(row)


def test_targeted_provision_only_claims_selected_empty_slot(db, at):
    from mirror_control.public_slot_worker import claim_create_on

    def enqueue(c, key, addr):
        row = slots.create_on(c, 'operator', key*24, 'test', ['plus'], False,
                              'socks5h://fixture:synthetic@'+addr+':1080', at)
        ref = c.execute('SELECT id FROM public_slot_operations WHERE slot_id=?',
                        (row['slot_id'],)).fetchone()[0]
        return row, ref
    first, old = db.write_now(lambda c: enqueue(c, 'a', '8.8.8.8'))
    second, wanted = db.write_now(lambda c: enqueue(c, 'b', '1.1.1.1'))
    job = db.write_now(lambda c: claim_create_on(c, wanted, at+1))
    import json
    assert json.loads(job['payload_json'])['ref'] == wanted
    assert db.read_now(lambda c: c.execute(
        "SELECT state FROM jobs WHERE json_extract(payload_json,'$.ref')=?", (old,)).fetchone()[0]) == 'queued'
    db.write_now(lambda c: c.execute("UPDATE public_slot_operations SET action='proxy' WHERE id=?", (old,)))
    with pytest.raises(ValueError, match='new_empty_slot_required'):
        db.write_now(lambda c: claim_create_on(c, old, at+1))


async def test_create_only_connector_cannot_change_existing_slots(db, at):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from mirror_control import management

    app = FastAPI()
    key = 'test-key-' + 'x'*32
    management.install(app, db, owner='commercial', key=key, runtime_actions={'slots_create'})
    headers = {'x-management-key':key, 'x-management-actor':'operator',
               'x-management-owner':'commercial'}
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        spec = (await client.get('/internal/manage/v1/data/slots', headers=headers)).json()
        assert spec['actions'] == [] and spec['create_actions'] == ['create']
        endpoint = '/internal/manage/v1/operations'
        base = {'operation_id':'slot-provision-only-test', 'resource':'slots', 'reason':'fixture',
                'target':'', 'version':'', 'action':'create',
                'values':{'name':'trial', 'tiers':['plus'], 'exclusive':False,
                          'proxy_url':'socks5h://fixture:synthetic@8.8.8.8:1080'}}
        assert (await client.post(endpoint, headers=headers, json={**base, 'action':'delete',
                                  'target':'vm-plus-pool-1'})).status_code == 409
        bad = {**base, 'values':{**base['values'], 'proxy_url':'socks5h://8.8.8.8:1080'}}
        assert (await client.post(endpoint, headers=headers, json=bad)).status_code == 422
        result = await client.post(endpoint, headers=headers, json=base)
        assert result.status_code == 200 and result.json()['state'] == 'queued'
        assert result.json()['job_id']


def test_controller_failed_ensure_restores_checkpoint(monkeypatch):
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('slot_controller',Path(__file__).parents[1]/'runtime/controller.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    controller=object.__new__(module.Controller)
    calls=[]
    monkeypatch.setattr(controller,'checkpoint',lambda sid:{'original':True})
    monkeypatch.setattr(controller,'_execute',lambda data:{'ready':False})
    monkeypatch.setattr(controller,'restore',lambda sid,saved:calls.append((sid,saved)))
    with pytest.raises(ValueError,match='runtime_not_ready'):
        controller.execute({'slot_id':'pb-slot-'+'a'*16,'action':'ensure'})
    assert calls==[('pb-slot-'+'a'*16,{'original':True})]


def test_maintenance_credentials_cannot_enable_serving_or_cross_task(db,at):
    from mirror_control import accounts, clock
    from mirror_control import public_benefit as pb

    from tests.conftest import add_account
    with clock.frozen(at):
        add_account(db)
        from mirror_control import access
        grant=db.write_now(lambda c:access.create_on(c,'test','subject','plus',at+3600,'request',at))
        lease=db.read_now(lambda c:pb._lease(c.execute('SELECT * FROM pb_leases WHERE lease_id=?',(grant['grant_id'],)).fetchone()))
        db.write_now(lambda c:pb.start_task_on(c,lease.lease_id,'running-task','chat',at))
        # A running normal task is insufficient: only explicit admin maintenance.
        def get(task):
            return db.read_now(lambda c:accounts.credentials_for_on(c,lease.account_id,maintenance_task=(lease.lease_id,task)))
        assert get('running-task') is None
        db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id=?",(lease.account_id,)))
        db.write_now(lambda c:c.execute("UPDATE pb_leases SET released_at=?,release_reason='admin_maintenance' WHERE lease_id=?",(at,lease.lease_id)))
        assert db.read_now(lambda c:accounts.credentials_for_on(c,lease.account_id)) is None
        assert get('running-task') is not None
        assert get('other-task') is None
        db.write_now(lambda c:pb.finish_task_on(c,lease.lease_id,'running-task','completed',at))
        assert get('running-task') is None


def test_owned_sync_recovers_transport_error_but_does_not_clear_drift(db,at,monkeypatch):
    from mirror_control import chrome_transport, chrome_worker
    from mirror_control import public_slot_worker as worker
    seed_slot(db,at,'vm-plus-pool-1');db.write_now(lambda c:slots.adopt_on(c,at))
    db.write_now(lambda c:c.execute("UPDATE public_slots SET source='managed'"))
    snapshot=db.read_now(lambda c:dict(c.execute('SELECT * FROM slot_snapshots').fetchone()))
    monkeypatch.setattr(chrome_transport,'route',lambda *a:{'timezone':snapshot['proxy_timezone'],'proxy_id':snapshot['proxy_id']})
    monkeypatch.setattr(chrome_transport,'runtime_ready',lambda *a:True)
    monkeypatch.setattr(chrome_worker,'probe_egress',lambda *a:{'exit_ip':snapshot['exit_ip'],'timezone':snapshot['proxy_timezone']})
    for error,expected in [('runtime_unavailable',''),('egress_drift','egress_drift')]:
        db.write_now(lambda c:c.execute('UPDATE slot_snapshots SET last_error=?',(error,)))
        worker.sync_owned(db,{})
        assert db.read_now(lambda c:c.execute('SELECT last_error FROM slot_snapshots').fetchone()[0])==expected


async def test_recovery_credentials_endpoint_requires_internal_key(db,at):
    from httpx import ASGITransport, AsyncClient
    from mirror_control.web import build
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
        path='/internal/tasks/recovery-credentials?account_id=account&lease_id=lease&task_id=task'
        assert (await client.get(path)).status_code==403
        assert (await client.get(path,headers={'x-mirror-internal-key':'synthetic-key'})).status_code==404


def test_controller_repeated_delete_finishes_route_cleanup(tmp_path, monkeypatch):
    import importlib.util
    import json
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('slot_controller_delete', Path(__file__).parents[1]/'runtime/controller.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    sid = 'pb-slot-'+'b'*16
    routes = tmp_path/'routes.json'
    routes.write_text(json.dumps({'slots': {sid: {'private': True}, 'unrelated': {'keep': True}}}))
    controller = object.__new__(module.Controller)
    controller.cfg = {'routes_file': str(routes)}
    controller.entries = {sid: {'deleted': True, 'config': {}}}
    calls = []
    monkeypatch.setattr(controller, 'relay_ports', lambda: calls.append('relay'))
    monkeypatch.setattr(controller, 'run', lambda *a: pytest.fail('already deleted resource must not be restarted'))
    assert controller.execute({'slot_id': sid, 'action': 'delete'}) == {'deleted': True}
    assert json.loads(routes.read_text()) == {'slots': {'unrelated': {'keep': True}}}
    assert calls == ['relay']
    with pytest.raises(ValueError, match='slot_deleted'):
        controller.execute({'slot_id': sid, 'action': 'inspect'})


@pytest.mark.parametrize('field,value,error', [
    ('proxy_id', 'different-route', 'proxy_route_mismatch'),
    ('timezone', 'Europe/London', 'timezone_route_mismatch'),
])
def test_owned_sync_rejects_route_conflict_and_recovers(db, at, monkeypatch, field, value, error):
    from mirror_control import chrome_transport, chrome_worker
    from mirror_control import public_slot_worker as worker

    from tests.conftest import add_account
    seed_slot(db, at)
    add_account(db, 'serving', at=at)
    db.write_now(lambda c: slots.adopt_on(c, at))
    db.write_now(lambda c: c.execute("UPDATE public_slots SET source='managed'"))
    before = db.read_now(lambda c: dict(c.execute("SELECT * FROM accounts WHERE account_id='serving'").fetchone()))
    route = {'timezone': 'America/New_York', 'proxy_id': 'azure'}
    route[field] = value
    monkeypatch.setattr(chrome_transport, 'route', lambda *a: route)
    monkeypatch.setattr(chrome_transport, 'runtime_ready', lambda *a: True)
    monkeypatch.setattr(chrome_worker, 'probe_egress', lambda *a: {'exit_ip': '192.0.2.8', 'timezone': 'America/New_York'})
    worker.sync_owned(db, {})
    result = db.read_now(lambda c: dict(c.execute('SELECT * FROM slot_snapshots').fetchone()))
    assert result['chrome_ready'] == result['schedulable'] == 0
    assert result['last_error'] == error
    assert db.read_now(lambda c: dict(c.execute("SELECT * FROM accounts WHERE account_id='serving'").fetchone())) == before
    route.update(timezone='America/New_York', proxy_id='azure')
    worker.sync_owned(db, {})
    result = db.read_now(lambda c: dict(c.execute('SELECT * FROM slot_snapshots').fetchone()))
    assert result['chrome_ready'] == result['schedulable'] == 1
    assert result['last_error'] == ''
