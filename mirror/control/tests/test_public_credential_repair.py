"""Credential repair preserves anonymous ownership, using only synthetic secrets."""
import json

import pytest
from mirror_control import chrome_transport, chrome_worker, clock
from mirror_control import public_benefit as pb
from mirror_control import public_st_import as st
from mirror_control import slot_observability as snapshots

from tests.seed import bundle
from tests.test_public_st_import import TOKEN, seed


def setup_repair(db, at):
    seed(db, at)
    aid = 'fixture-1-0'
    def setup(c):
        c.execute("UPDATE accounts SET egress_id='g-slot',client_egress_id='g-slot',upstream_email='fixture@example.test' WHERE account_id=?", (aid,))
        c.execute("INSERT INTO pb_visitors VALUES ('visitor',?)", (at,))
        owner=c.execute("INSERT INTO pb_owners(visitor_hash,account_id) VALUES ('visitor',?)",(aid,)).lastrowid
        c.execute("INSERT INTO pb_leases(lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at,expires_at) VALUES ('lease',?,'visitor',?,'plus',?,?,?)",(owner,aid,at,at,at+3600))
        c.execute("INSERT INTO pb_content VALUES (?,'old-conversation',?,?)", (aid,owner,at))
        c.execute("INSERT INTO pb_tickets VALUES (?,'lease',?,?)", (pb._digest('original-ticket'),at+60,at))
        c.execute("INSERT INTO pb_tasks(task_id,lease_id,kind,state,started_at) VALUES ('task','lease','research','running',?)",(at,))
    db.write_now(setup)
    return aid


def execute(db, at, monkeypatch, identity='fixture-1-0', plan='plus', hook=None):
    import mirror.import_validation
    monkeypatch.setattr(chrome_transport,'route',lambda *a:{'base_url':'http://runtime.internal:8793','timezone':'America/New_York'})
    async def request(*args): return bundle()
    monkeypatch.setattr(chrome_transport,'request',request)
    async def validate(b,p,j,proxy,expected_id,tier,exit_ip,**kwargs):
        assert expected_id=='fixture-1-0' and kwargs['expected_email']=='fixture@example.test'
        if hook: hook()
        return {'identity':{'account_id':identity,'email':'fixture@example.test','plan':plan},'profile':p,'jar':j,'exit_ip':'192.0.2.8'}
    monkeypatch.setattr(mirror.import_validation,'validate',validate)
    job=db.write_now(lambda c:snapshots.claim_on(c,at,kinds=('chrome.st',)))
    with clock.frozen(at):chrome_worker.execute(db,{},job)


def snapshot(db):
    return db.read_now(lambda c:{t:[tuple(r) for r in c.execute('SELECT * FROM '+t)] for t in ('pb_owners','pb_leases','pb_tasks','pb_content','pb_tickets')})


def test_repair_busy_active_preserves_ownership_and_running_task(db,at,monkeypatch):
    aid=setup_repair(db,at)
    before=snapshot(db)
    row=db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'a'*32,at,aid,repair=True))
    execute(db,at,monkeypatch)
    result=db.read_now(lambda c:dict(c.execute('SELECT * FROM chrome_imports WHERE id=?',(row['id'],)).fetchone()))
    assert result['state']=='committed'
    assert snapshot(db)==before
    assert db.read_now(lambda c:pb.snapshot_on(c,aid))['owned']['old-conversation']=='pb-1@b-1'
    with clock.frozen(at+1):
        assert db.read_now(lambda c:pb.validate_on(c,'original-ticket',aid,'pb-1','b-1',at+1))
    assert db.read_now(lambda c:pb._grant_row(c,'original-ticket')['owner_id'])==1
    account=db.read_now(lambda c:dict(c.execute('SELECT * FROM accounts WHERE account_id=?',(aid,)).fetchone()))
    assert account['status']=='active' and account['slot_id']=='vm-plus-pool-1'
    assert account['slot_webchat_id']==row['profile_id']
    assert db.write_now(lambda c:pb.finish_task_on(c,'lease','task','completed',at+1))
    assert TOKEN not in str(result) and TOKEN not in db.read_now(lambda c:str([tuple(r) for r in c.execute('SELECT * FROM audit_events')]))


@pytest.mark.parametrize('identity,plan,hook,error',[
    ('wrong','plus',None,'account_changed'),
    ('fixture-1-0','pro',None,'plan_mismatch'),
    ('fixture-1-0','plus','revision','account_changed'),
    ('fixture-1-0','plus','proxy','repair_binding_changed'),
])
def test_repair_rejects_identity_plan_and_concurrent_changes(db,at,monkeypatch,identity,plan,hook,error):
    aid=setup_repair(db,at)
    before=snapshot(db)
    row=db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'b'*32,at,aid,repair=True))
    mutate=None
    if hook=='revision':mutate=lambda:db.write_now(lambda c:c.execute('UPDATE accounts SET revision=revision+1 WHERE account_id=?',(aid,)))
    if hook=='proxy':mutate=lambda:db.write_now(lambda c:c.execute("UPDATE accounts SET egress_id=NULL WHERE account_id=?",(aid,)))
    execute(db,at,monkeypatch,identity,plan,mutate)
    result=db.read_now(lambda c:dict(c.execute('SELECT * FROM chrome_imports WHERE id=?',(row['id'],)).fetchone()))
    assert result['state']=='failed' and result['error']==error
    assert snapshot(db)==before
    assert db.read_now(lambda c:c.execute('SELECT slot_webchat_id FROM accounts WHERE account_id=?',(aid,)).fetchone()[0])=='profile-0'


def test_repair_cannot_move_or_change_tier_and_normal_update_remains_busy(db,at):
    aid=setup_repair(db,at)
    for fields in ({'slot_id':'vm-plus-pool-2'},{'tier':'pro'}):
        with pytest.raises(ValueError,match='repair_binding_changed'):
            db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'c'*32,at,aid,repair=True,**fields))
    db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id=?",(aid,)))
    with pytest.raises(ValueError,match='account_busy'):
        db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'d'*32,at,aid))


def test_old_worker_cannot_treat_repair_as_ordinary_import(db,at,monkeypatch):
    """The previous payload schema fails closed before any upstream request."""
    aid=setup_repair(db,at)
    row=db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'e'*32,at,aid,repair=True))
    payload=db.read_now(lambda c:json.loads(c.execute('SELECT bundle_json FROM chrome_imports WHERE id=?',(row['id'],)).fetchone()[0]))
    # v3.4.1 execute reads this exact field before request('/import-session').
    with pytest.raises(KeyError): st.token_value(payload['session_token'])
    assert payload['repair'] is True


@pytest.mark.parametrize('state',['paused','off'])
def test_repair_retains_operator_state(db,at,monkeypatch,state):
    aid=setup_repair(db,at)
    db.write_now(lambda c:c.execute('UPDATE accounts SET status=? WHERE account_id=?',(state,aid)))
    row=db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'f'*32,at,aid,repair=True))
    execute(db,at,monkeypatch)
    assert db.read_now(lambda c:c.execute('SELECT state FROM chrome_imports WHERE id=?',(row['id'],)).fetchone()[0])=='committed'
    assert db.read_now(lambda c:c.execute('SELECT status FROM accounts WHERE account_id=?',(aid,)).fetchone()[0])==state


def test_parallel_repairs_only_first_verified_commit_wins(db,at,monkeypatch):
    aid=setup_repair(db,at)
    rows=[db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,key*32,at,aid,repair=True)) for key in ('g','h')]
    execute(db,at,monkeypatch)
    execute(db,at,monkeypatch)
    results=db.read_now(lambda c:[dict(c.execute('SELECT * FROM chrome_imports WHERE id=?',(r['id'],)).fetchone()) for r in rows])
    assert sorted(r['state'] for r in results)==['committed','failed']
    assert next(r for r in results if r['state']=='failed')['error']=='account_changed'


async def test_repair_admin_route_is_authenticated_csrf_protected_and_explicit(db,at):
    from httpx import ASGITransport, AsyncClient
    from mirror_control import admins, csrf
    from mirror_control.web import build
    aid=setup_repair(db,at)
    db.write_now(lambda c:admins.create_on(c,'operator','synthetic-password'))
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
    with clock.frozen(at):
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            headers={'origin':'https://public.test'}
            data={'session_token':TOKEN,'request_key':'i'*32,'account_id':aid,'repair':'1','tier':'plus','slot_id':'vm-plus-pool-1'}
            assert (await client.post('/admin/imports',headers=headers,data=data)).status_code==401
            await client.post('/admin/login',headers=headers,data={'username':'operator','password':'synthetic-password'})
            assert (await client.post('/admin/imports',headers=headers,data=data)).status_code==403
            page=await client.get('/admin?update='+aid+'&repair=1')
            assert '修复同账号登录' in page.text and '保留历史、席位、任务' in page.text
            data['csrf_token']=csrf.token_for(client.cookies[admins.COOKIE])
            response=await client.post('/admin/imports',headers=headers,data=data)
            assert response.status_code==303 and '?import=' in response.headers['location']
            assert TOKEN not in response.text and TOKEN not in str(response.headers)


def test_normal_update_rechecks_tasks_after_upstream_validation(db,at,monkeypatch):
    aid=setup_repair(db,at)
    db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id=?",(aid,)))
    db.write_now(lambda c:c.execute("UPDATE pb_tasks SET state='completed' WHERE task_id='task'"))
    row=db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'j'*32,at,aid))
    execute(db,at,monkeypatch,hook=lambda:db.write_now(lambda c:c.execute("UPDATE pb_tasks SET state='running' WHERE task_id='task'")))
    result=db.read_now(lambda c:dict(c.execute('SELECT * FROM chrome_imports WHERE id=?',(row['id'],)).fetchone()))
    assert result['state']=='failed' and result['error']=='account_busy'
    assert db.read_now(lambda c:c.execute('SELECT slot_webchat_id FROM accounts WHERE account_id=?',(aid,)).fetchone()[0])=='profile-0'


@pytest.mark.parametrize('blocker', [None, 'running_at_submit', 'running_at_commit', 'public_borrow'])
def test_managed_slot_move_preserves_paid_binding_and_old_conversation(
        db, at, monkeypatch, blocker):
    from mirror_control import accounts, management, public_slots

    from tests.seed import seed_slot

    aid = setup_repair(db, at)
    sid = 'pb-slot-' + 'c'*16
    seed_slot(db, at, sid)
    def configure(c):
        public_slots.adopt_on(c, at)
        c.execute("UPDATE public_slots SET source='managed',proxy_trusted=0 WHERE slot_id=?", (sid,))
        if blocker != 'running_at_submit':
            c.execute("UPDATE pb_tasks SET state='completed',finished_at=? WHERE task_id='task'", (at,))
        c.execute("INSERT INTO pb_task_recovery(task_id,lost_at,deadline_at,last_checked_at)"
                  " VALUES ('task',?,?,?)", (at-30, at+60, at-10))
        if blocker == 'public_borrow':
            c.execute("INSERT INTO pool_leases(site,lease_id,request_id,account_id,seat,created_at,expires_at)"
                      " VALUES ('public','borrow','request',?,'seat',?,?)", (aid, at, at+60))
        accounts.put_credentials_on(c, aid, session_token=TOKEN, at=at)
    def prepare(c):
        current = management.row_on(c, 'accounts', aid)
        return management.mutate_on(c, 'operator', {
            'operation_id': 'test-move-without-new-token-1', 'resource': 'accounts',
            'target': aid, 'action': 'move_slot', 'reason': 'test original identity',
            'version': management.digest(current), 'values': {'slot_id': sid},
        }, at)
    db.write_now(configure)
    before = snapshot(db)
    def recovery():
        return db.read_now(lambda c: tuple(c.execute('SELECT * FROM pb_task_recovery').fetchone()))
    recovery_before = recovery()
    if blocker in ('running_at_submit', 'public_borrow'):
        with pytest.raises(ValueError, match='account_busy'):
            db.write_now(prepare)
        assert snapshot(db) == before and recovery() == recovery_before
        return
    queued = db.write_now(prepare)
    assert queued['state'] == 'queued'
    row = db.read_now(lambda c: c.execute(
        'SELECT bundle_json FROM chrome_imports WHERE id=?', (queued['job_id'],)).fetchone())
    assert json.loads(row[0]) == {'move': True}

    def restart_task():
        db.write_now(lambda c: c.execute("UPDATE pb_tasks SET state='running' WHERE task_id='task'"))

    execute(db, at, monkeypatch, hook=restart_task if blocker == 'running_at_commit' else None)
    actual = snapshot(db)
    assert recovery() == recovery_before
    for name in ('pb_owners','pb_leases','pb_content','pb_tickets'):
        assert actual[name] == before[name]
    account = db.read_now(lambda c: accounts.get_on(c, aid))
    state = db.read_now(lambda c: tuple(c.execute(
        'SELECT state,error FROM chrome_imports WHERE id=?', (queued['job_id'],)).fetchone()))
    if blocker == 'running_at_commit':
        assert state == ('failed', 'account_busy')
        assert account['slot_id'] == 'vm-plus-pool-1'
    else:
        assert state == ('committed', '')
        assert account['slot_id'] == sid
        assert actual['pb_tasks'] == before['pb_tasks']
    assert account['status'] == 'active'
