"""Credential repair preserves anonymous ownership, using only synthetic secrets."""
import json

import pytest

from carpool import chrome_transport, chrome_worker, clock
from carpool import public_benefit as pb
from carpool import public_st_import as st
from carpool import slot_observability as snapshots
from tests.test_public_st_import import TOKEN, seed
from tests.test_slot_onboarding import bundle


def setup_repair(db, at):
    seed(db, at)
    aid = 'fixture-1-0'
    def setup(c):
        c.execute("UPDATE accounts SET egress_id='g-slot',client_egress_id='g-slot',upstream_email='fixture@example.test' WHERE account_id=?", (aid,))
        c.execute("INSERT INTO pb_visitors VALUES ('visitor',?)", (at,))
        owner=c.execute("INSERT INTO pb_owners(visitor_hash,account_id) VALUES ('visitor',?)",(aid,)).lastrowid
        c.execute("INSERT INTO pb_leases(lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at) VALUES ('lease',?,'visitor',?,'plus',?,?)",(owner,aid,at,at))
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
    from carpool.public_web import build
    from httpx import ASGITransport, AsyncClient

    from carpool import admins, csrf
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
