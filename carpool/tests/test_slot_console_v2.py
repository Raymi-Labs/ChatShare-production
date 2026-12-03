"""Fleet v2 contracts, using synthetic accounts and panel transports only."""
import json

import pytest

from carpool import accounts, chrome_imports, clock, serviceability
from carpool import slot_observability as snapshots
from tests.conftest import add_account
from tests.test_slot_onboarding import seed_slot


def seed_paid(db, at):
    from carpool import slot_mapping
    for prefix, (vm, _member) in slot_mapping.SEED.items():
        seed_slot(db, at, vm)
        aid = prefix + '-fixture'
        add_account(db, aid, tier='pro' if prefix == 'e27a3a25' else 'plus')
        db.write_now(lambda c: c.execute(
            "UPDATE accounts SET slot_id='',slot_webchat_id='',egress_id=NULL,client_egress_id='' WHERE account_id=?", (aid,)))
    for vm in {v[0] for v in slot_mapping.SEED.values()}:
        members = [{'id': member, 'concurrency': 1, 'weight': 1} for slot, member in slot_mapping.SEED.values() if slot == vm]
        db.write_now(lambda c: c.execute('UPDATE slot_snapshots SET pool_members=? WHERE slot_id=?', (json.dumps(members), vm)))
    db.write_now(lambda c: c.execute("UPDATE slot_snapshots SET tiers='[\"pro\"]' WHERE slot_id='vm-pro-dual'"))
    for prefix in ('e5f5ae43', '798fce3f', '40fd4a3c', '3591e564', '31fa1869'):
        add_account(db, prefix + '-fixture', tier='free', purpose='free')
        db.write_now(lambda c: c.execute("UPDATE accounts SET slot_id='',egress_id=NULL WHERE account_id=?", (prefix + '-fixture',)))


def test_mapping_apply_overwrite_undo_audit_and_direct_hotfix(db, at):
    from carpool import slot_mapping
    seed_paid(db, at)
    aid = 'ce0373ce-fixture'
    old = db.read_now(lambda c: accounts.credentials_for_on(c, aid))
    assert old and db.read_now(lambda c: serviceability.get_on(c, aid)) is None
    batch = db.write_now(lambda c: slot_mapping.apply_on(c, 'admin', at))
    rows = db.read_now(lambda c: slot_mapping.latest_on(c))['rows']
    assert len(rows) == 9 and all(r['state'] == 'pending' for r in rows)
    assert batch
    payload = db.read_now(lambda c: accounts.credentials_for_on(c, aid))
    assert payload == old
    assert payload['version'] == old['version'] and payload['binding_version'] == old['binding_version']
    assert db.read_now(lambda c: serviceability.get_on(c, aid)) is None
    free = 'e5f5ae43-fixture'
    assert db.read_now(lambda c: serviceability.serviceable_on(c, free))
    assert db.read_now(lambda c: serviceability.get_on(c, free)) is None
    assert chrome_imports.suggest(free) is None
    row = next(r for r in rows if r['account_id'] == aid)
    assert row['old']['slot_id'] == '' and row['new']['slot_webchat_id'] == 'plus-01'
    assert row['probe_job_id']
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM slot_jobs WHERE kind='slot.probe'").fetchone()[0]) == 5
    db.write_now(lambda c: slot_mapping.undo_on(c, batch, row['id'], 'admin', at + 1))
    restored = db.read_now(lambda c: accounts.credentials_for_on(c, aid))
    assert restored and restored == payload
    assert db.read_now(lambda c: accounts.get_on(c, aid))['slot_id'] == ''
    assert db.read_now(lambda c: serviceability.get_on(c, aid)) is None
    audit = db.read_now(lambda c: c.execute("SELECT action FROM audit_events WHERE action LIKE 'slot.mapping.%'").fetchall())
    assert len(audit) == 11
    with pytest.raises(ValueError, match='mapping_not_applied'):
        db.write_now(lambda c: slot_mapping.undo_on(c, batch, row['id'], 'admin', at + 2))


def test_mapping_failed_row_is_atomic_and_undo_fences_new_binding(db, at):
    from carpool import slot_mapping
    seed_paid(db, at)
    db.write_now(lambda c: c.execute("UPDATE accounts SET slot_id='vm-plus-pool-1',slot_webchat_id='plus-01' WHERE account_id='e5f5ae43-fixture'"))
    batch = db.write_now(lambda c: slot_mapping.apply_on(c, 'admin', at))
    result = db.read_now(lambda c: slot_mapping.latest_on(c))
    failed = next(r for r in result['rows'] if r['account_id'] == 'ce0373ce-fixture')
    assert failed['state'] == 'failed' and failed['error'] == 'profile_owned'
    assert db.read_now(lambda c: accounts.get_on(c, failed['account_id']))['slot_id'] == ''
    row = next(r for r in result['rows'] if r['state'] == 'pending')
    db.write_now(lambda c: c.execute("UPDATE accounts SET binding_revision=binding_revision+1 WHERE account_id=?", (row['account_id'],)))
    with pytest.raises(ValueError, match='mapping_changed'):
        db.write_now(lambda c: slot_mapping.undo_on(c, batch, row['id'], 'admin', at + 1))


def test_sync_interval_and_stale_boundary(db, at):
    from carpool import chrome_worker
    slot = seed_slot(db, at)
    assert snapshots.INTERVAL == 300
    assert not db.read_now(lambda c: snapshots.get_on(c, slot, at + 899))['stale']
    assert db.read_now(lambda c: snapshots.get_on(c, slot, at + 900))['stale']
    db.write_now(lambda c: chrome_worker.schedule_on(c, at))
    first = db.write_now(lambda c: snapshots.claim_on(c, at))
    db.write_now(lambda c: snapshots.finish_on(c, first, at))
    db.write_now(lambda c: chrome_worker.schedule_on(c, at + 299))
    assert db.write_now(lambda c: snapshots.claim_on(c, at + 299)) is None
    db.write_now(lambda c: chrome_worker.schedule_on(c, at + 300))
    assert db.write_now(lambda c: snapshots.claim_on(c, at + 300))['kind'] == 'slot.sync'


def test_panel_egress_atomic_private_and_gate_revision(db, at):
    from carpool import slot_egress
    slot = seed_slot(db, at)
    proxy = {'id': 'proxy-one', 'scheme': 'socks5', 'host': 'proxy.test', 'port': 1080,
             'username': 'synthetic', 'password': 'do-not-render', 'exit_ip': '192.0.2.8', 'timezone': 'America/New_York'}
    data = snapshots.normalize({'id': slot}, proxy=proxy)
    eid, _, _ = db.write_now(lambda c: slot_egress.save_on(c, slot, proxy, data, at))
    assert eid == 'g-slot'
    add_account(db, 'paid', egress_id=eid)
    db.write_now(lambda c: c.execute('UPDATE accounts SET slot_id=?,client_egress_id=? WHERE account_id=?', (slot, eid, 'paid')))
    before = db.read_now(lambda c: accounts.credentials_for_on(c, 'paid'))
    db.write_now(lambda c: slot_egress.save_on(c, slot, {**proxy, 'password': 'rotated-synthetic'}, data, at+1))
    after = db.read_now(lambda c: accounts.credentials_for_on(c, 'paid'))
    assert after == before
    assert db.read_now(lambda c: snapshots.get_on(c, slot, at))['drift']
    assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM egress WHERE egress_id=?', (eid,)).fetchone()[0]) == 1
    assert 'do-not-render' not in db.read_now(lambda c: json.dumps([dict(r) for r in c.execute('SELECT * FROM audit_events')]))
    assert 'do-not-render' not in json.dumps(data)
    with pytest.raises(ValueError):
        db.write_now(lambda c: slot_egress.save_on(c, slot, {**proxy, 'port': 0}, data, at+2))
    assert db.read_now(lambda c: accounts.credentials_for_on(c, 'paid')) == after


def test_slot_job_lease_projection_and_export_queue_isolation(db, at):
    from carpool import slots
    seed_slot(db, at)
    job_id = db.write_now(lambda c: snapshots.enqueue_on(c, 'slot.sync', 'all', 'admin', at))
    assert db.write_now(lambda c: slots.claim_next_on(c, at)) is None
    first = db.write_now(lambda c: snapshots.claim_on(c, at))
    second = db.write_now(lambda c: snapshots.claim_on(c, at+301))
    with pytest.raises(ValueError, match='job_expired'):
        db.write_now(lambda c: snapshots.finish_on(c, first, at+302))
    db.write_now(lambda c: snapshots.finish_on(c, second, at+302, 'panel_read_failed'))
    row = db.read_now(lambda c: c.execute('SELECT * FROM slot_jobs WHERE host_job_id=?', (job_id,)).fetchone())
    assert row['state'] == 'failed' and row['attempt'] == 2 and row['detail'] == 'panel_read_failed'


def test_vm_parallel_claims_and_st_require_real_capture(db, at):
    from carpool.linux_chrome import capture_profile, manual_form, replace_session

    from tests.test_slot_onboarding import bundle
    one = seed_slot(db, at)
    two = seed_slot(db, at, 'vm-plus-pool-2')
    db.write_now(lambda c: c.execute('UPDATE slot_snapshots SET pool_members=?', (json.dumps([{'id':p,'concurrency':1,'weight':1} for p in ('plus-01','plus-02')]),)))
    drafts = [db.write_now(lambda c: chrome_imports.create_on(c, 'admin', 'sid', '', 'plus', vm, True, at, profile)) for vm, profile in ((one,'plus-01'), (one,'plus-02'), (two,'plus-01'))]
    for d in drafts:
        db.write_now(lambda c: chrome_imports.queue_on(c, d['id'], 'admin', 'sid', 'open', at))
    first = db.write_now(lambda c: snapshots.claim_on(c, at))
    second = db.write_now(lambda c: snapshots.claim_on(c, at))
    slots = {db.read_now(lambda c: c.execute('SELECT slot_id FROM chrome_imports WHERE id=?', (json.loads(j['payload_json'])['ref'],)).fetchone()[0]) for j in (first, second)}
    assert slots == {one, two}
    assert db.write_now(lambda c: snapshots.claim_on(c, at)) is None
    token = 'synthetic-manual'
    assert manual_form({'session_token': token}) == {'session_token': token}
    data = replace_session(bundle(), token)
    _, jar = capture_profile(data, 'America/New_York')
    assert jar['__Secure-next-auth.session-token'] == token
    assert data['client_profile'] == bundle()['client_profile']
    fresh = db.write_now(lambda c: chrome_imports.create_on(c, 'admin', 'sid', '', 'plus', two, True, at, 'plus-02'))
    with pytest.raises(ValueError, match='browser_required_for_st'):
        db.write_now(lambda c: chrome_imports.queue_on(c, fresh['id'], 'admin', 'sid', 'validate', at, manual_form({'session_token': token})))


def test_private_bridge_requires_exact_private_host_and_port():
    from carpool.private_endpoint import allowed
    assert allowed('http://172.30.0.1:8787', '172.30.0.1')
    for url, host in [('http://172.30.0.1:8787', ''), ('http://172.30.0.2:8787', '172.30.0.1'),
                      ('http://0.0.0.0:8787', '0.0.0.0'), ('http://8.8.8.8:8787', '8.8.8.8'),
                      ('http://172.30.0.1', '172.30.0.1'), ('http://user:pass@172.30.0.1:8787', '172.30.0.1')]:
        assert not allowed(url, host)

from tests import test_console_v2

client = test_console_v2.client


async def test_dual_fleet_metrics_redirect_free_cards_and_mapping_csrf(client, db):
    import re
    c, _ = client
    now = clock.now()
    seed_paid(db, now)
    redirect = await c.get('/console/slots')
    assert redirect.status_code == 303 and redirect.headers['location'] == '/console/fleet?view=vm'
    page = await c.get('/console/fleet')
    assert page.status_code == 200
    assert page.text.count('class="fleet-card account-card"') == 14
    assert '<section class="fleet-metrics"' in page.text
    for title in ('VM 运行数','可调度槽位数','账号健康','付费席位','Free 载客数','stale 快照数','待处理任务数','Chrome 会话数'):
        assert title in page.text
    free = re.findall(r'<article class="fleet-card account-card"[^>]+data-tier="free">(.*?)</article>', page.text, re.S)
    assert len(free) == 5
    assert all('未绑槽位' in card and '打开 Chrome' not in card and '/imports' not in card for card in free)
    assert 'pagination' not in page.text and '0 / 45' in page.text
    csrf = re.search(r'data-csrf="([^"]+)"', page.text)[1]
    assert (await c.post('/console/mappings', json={'confirmed':'yes'})).status_code == 403
    applied = await c.post('/console/mappings', json={'confirmed':'yes','_csrf':csrf}, headers={'Origin':'http://test'})
    assert applied.status_code == 303
    vm = await c.get('/console/fleet?view=vm')
    assert vm.status_code == 200 and '撤销此行' in vm.text and 'vm-grid' in vm.text
    assert 'NEVER_RENDER' not in vm.text
    assert (await c.get('/console/fleet?view=account&layout=table')).status_code == 200
    detail = await c.get('/console/slots/vm-plus-pool-1?fragment=1')
    assert detail.status_code == 200 and 'plus-01' in detail.text
    assert (await c.get('/console/fleet/e5f5ae43-fixture?fragment=1')).status_code == 200


async def test_empty_and_stale_never_render_success(client, db):
    c, _ = client
    page = await c.get('/console/fleet?view=vm')
    assert '还未同步' in page.text and '<strong>—</strong>' in page.text
    seed_slot(db, clock.now() - 901)
    page = await c.get('/console/fleet?view=vm')
    assert 'stale' in page.text and 'badge healthy' not in page.text


async def test_chrome_new_tab_and_pasted_st_no_echo(client, db):
    import re
    c, _ = client
    slot = seed_slot(db, clock.now())
    page = await c.get('/console/imports')
    csrf = re.search(r'data-csrf="([^"]+)"', page.text)[1]
    response = await c.post('/console/imports', json={'_csrf':csrf,'tier':'plus','slot_id':slot,'confirmed':'yes'}, headers={'Origin':'http://test'})
    path = response.headers['location']
    db.write_now(lambda conn: conn.execute("UPDATE chrome_imports SET state='browser',chrome_session=?", ('c'*32,)))
    page = await c.get(path)
    assert 'target="_blank"' in page.text and '<iframe' not in page.text
    response = await c.post(path+'/validate', json={'_csrf':csrf,'session_token':'manual-synthetic'}, headers={'Origin':'http://test'})
    assert response.status_code == 303
    assert 'manual-synthetic' not in (await c.get(path)).text


def test_mapping_does_not_resurrect_invalid_credential_binding(db, at):
    from carpool import slot_mapping
    seed_paid(db, at)
    db.write_now(lambda c: c.execute("UPDATE account_credentials SET binding_revision=-1 WHERE account_id='ce0373ce-fixture'"))
    db.write_now(lambda c: slot_mapping.apply_on(c, 'admin', at))
    assert db.read_now(lambda c: accounts.credentials_for_on(c, 'ce0373ce-fixture')) is None


def test_pasted_st_worker_uses_capture_and_rejection_identity(db, at, monkeypatch):
    import sys
    from types import ModuleType

    from carpool import chrome_worker
    from tests.test_slot_onboarding import bundle
    monkeypatch.setattr(clock, 'now', lambda: at)
    slot = seed_slot(db, at)
    draft = db.write_now(lambda c: chrome_imports.create_on(c, 'admin','sid','','plus',slot,True,at))
    db.write_now(lambda c: c.execute("UPDATE chrome_imports SET state='browser',chrome_session=? WHERE id=?", ('b'*32, draft['id'])))
    captured = []
    async def transport(route, method, path, *args, **kwargs):
        captured.append(path)
        return bundle()
    monkeypatch.setattr(chrome_worker.chrome_transport, 'route', lambda *a: {'base_url':'https://runtime.test','timezone':'America/New_York'})
    monkeypatch.setattr(chrome_worker.chrome_transport, 'request', transport)
    validator = ModuleType('mirror.import_validation')
    class Rejection(ValueError):
        actual = {'account_id':'actual-id','email':'actual@example.test','plan':'pro'}
    async def validate(data, profile, jar, proxy, *args):
        assert jar['__Secure-next-auth.session-token'] == 'pasted-synthetic'
        assert proxy == 'socks5h://relay.test:1080'
        raise Rejection('plan_mismatch')
    validator.validate = validate
    monkeypatch.setitem(sys.modules, 'mirror.import_validation', validator)
    db.write_now(lambda c: chrome_imports.queue_on(c, draft['id'],'admin','sid','validate',at,{'session_token':'pasted-synthetic'}))
    job = db.write_now(lambda c: snapshots.claim_on(c,at))
    chrome_worker.execute(db, {}, job)
    row = db.read_now(lambda c: chrome_imports.get_on(c,draft['id'],'admin','sid',at))
    assert row['state'] == 'failed' and row['error'] == 'plan_mismatch'
    assert chrome_imports.public(row)['summary'] == Rejection.actual
    assert not row['bundle_json'] and not row['verified_json']
    assert captured == ['/sessions/'+'b'*32+'/capture']
    assert not db.read_now(lambda c: c.execute('SELECT 1 FROM accounts').fetchone())
    assert 'actual@example.test' not in db.read_now(lambda c: json.dumps([dict(r) for r in c.execute('SELECT * FROM audit_events')]))


def test_sync_lane_cannot_be_starved_by_chrome_queue(db, at):
    seed_slot(db, at)
    draft = db.write_now(lambda c: chrome_imports.create_on(c,'admin','sid','','plus','vm-plus-pool-1',True,at))
    db.write_now(lambda c: chrome_imports.queue_on(c,draft['id'],'admin','sid','open',at))
    sync = db.write_now(lambda c: snapshots.enqueue_on(c,'slot.sync','all','admin',at+1))
    claimed = db.write_now(lambda c: snapshots.claim_on(c,at+1,kinds=('slot.sync','slot.probe')))
    assert claimed['job_id'] == sync
    assert db.write_now(lambda c: snapshots.claim_on(c,at+1,kinds=('chrome.open',)))['kind'] == 'chrome.open'


def test_metrics_read_transaction_does_not_mix_concurrent_population(db, at, tmp_path):
    from carpool.console.queries import fleet_console_on
    from carpool.db import Db
    seed_paid(db, at)
    other = Db(db.path)
    conn = db._connect()
    changed = []
    def trace(sql):
        if 'SELECT * FROM fleet' in sql and not changed:
            changed.append(True)
            other.write_now(lambda c: c.execute("UPDATE accounts SET status='paused' WHERE tier='plus'"))
    conn.set_trace_callback(trace)
    try:
        result = fleet_console_on(conn, {}, at)
    finally:
        conn.set_trace_callback(None)
        other.close()
    assert changed and len(result['fleet']['rows']) == 14
    assert next(m[1] for m in result['metrics'] if m[0]=='账号健康') == '0 / 14'
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM accounts WHERE status='active'").fetchone()[0]) == 6


def test_free_import_and_unlisted_profile_refused(db, at):
    slot = seed_slot(db, at)
    with pytest.raises(ValueError, match='tier_invalid'):
        db.write_now(lambda c: chrome_imports.create_on(c,'admin','sid','','free',slot,True,at))
    with pytest.raises(ValueError, match='profile_owned'):
        db.write_now(lambda c: chrome_imports.create_on(c,'admin','sid','','plus',slot,True,at,'not-a-member'))
    assert not db.read_now(lambda c: c.execute('SELECT 1 FROM chrome_imports').fetchone())


def test_failed_sync_rolls_back_egress_and_success_time(db, at, monkeypatch):
    from carpool import chrome_worker
    slot = seed_slot(db, at)
    monkeypatch.setattr(clock, 'now', lambda:at+30)
    def panel(config, path):
        if path.endswith('fleet-status'): return {'items':[{'id':slot}]}
        if path.endswith('proxies'): return {'proxies':[{'id':'azure','host':'proxy.test','port':1080,'scheme':'socks5','username':'fixture','password':'fixture'}]}
        if path.endswith('quota'): return {'accounts':[]}
        return {'vm':{'id':slot,'proxy_id':'azure','status':'running','schedulable':True}}
    def fail(*args, **kwargs):
        raise ValueError('synthetic_failure_after_egress')
    monkeypatch.setattr(snapshots, 'save_on', fail)
    with pytest.raises(chrome_worker.PanelError):
        chrome_worker.sync(db, {'slot_routes':{slot:{'tiers':['plus']}}}, read_panel=panel)
    assert not db.read_now(lambda c:c.execute('SELECT 1 FROM egress WHERE egress_id=?', ('g-slot-'+slot,)).fetchone())
    row = db.read_now(lambda c:snapshots.get_on(c,slot,at+30))
    assert row['last_synced_at'] == at and row['last_error'] == 'slot_metadata_invalid'


def test_mapping_missing_account_still_records_intended_target(db, at):
    from carpool import slot_mapping
    db.write_now(lambda c:slot_mapping.apply_on(c,'admin',at))
    rows = db.read_now(slot_mapping.latest_on)['rows']
    assert len(rows) == 9
    assert all(r['state']=='failed' and r['error']=='account_missing' and r['new']['slot_id'] and r['new']['slot_webchat_id'] for r in rows)


def test_manual_import_without_runtime_does_not_queue_close(db, at):
    from tests.test_slot_onboarding import verified
    slot = seed_slot(db, at)
    draft = db.write_now(lambda c:chrome_imports.create_on(c,'admin','sid','','plus',slot,True,at))
    verified(db,draft,at)
    db.write_now(lambda c:chrome_imports.commit_on(c,draft['id'],'admin','sid',True,at))
    assert db.read_now(lambda c:c.execute("SELECT COUNT(*) FROM jobs WHERE kind='chrome.close'").fetchone()[0]) == 0
