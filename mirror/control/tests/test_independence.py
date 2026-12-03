import pytest
from fastapi.testclient import TestClient
from mirror_control import access, clock
from mirror_control import public_benefit as runtime
from mirror_control.web import build

from tests.conftest import add_account


def test_no_business_database_or_routes(db):
    tables=db.read_now(lambda c:{r[0] for r in c.execute("select name from sqlite_master where type='table'")})
    assert not tables & {'users','orders','entitlements','pb_queue','pb_feedback','pb_email_archive'}
    assert db.read_now(lambda c:c.execute('pragma foreign_key_check').fetchall())==[]
    with TestClient(build(db,origin='https://control.test',mirror_origin='https://mirror.test',entry_key='internal')) as c:
        assert c.get('/admin/login').status_code==200
        for path in ['/identity','/enter/plus','/queue','/feedback','/register','/orders','/login']:
            assert c.get(path).status_code==404
            assert c.post(path).status_code==404
        assert c.post('/internal/account/credentials',json={'account_id':'a'}).status_code==403


def test_scope_idempotency_hard_expiry_and_background_finish(db):
    with clock.frozen(1800000000):
        at=clock.now();add_account(db,'a')
        def create(client):return db.write_now(lambda c:access.create_on(c,client,'same','plus',at+10,'idempotency-key-001',at))
        first=create('one');assert create('one')==first
        second=create('two');assert second['grant_id']!=first['grant_id']
        with pytest.raises(Exception):db.read_now(lambda c:access.get_on(c,'two',first['grant_id']))
        with pytest.raises(ValueError,match='idempotency_conflict'):
            db.write_now(lambda c:access.create_on(c,'one','different','plus',at+10,'idempotency-key-001',at))
        ticket=db.write_now(lambda c:access.ticket_on(c,'one',first['grant_id'],at))
        grant=db.write_now(lambda c:runtime.consume_on(c,ticket,at))
        assert grant.ends_at==at+10
        with pytest.raises(Exception):db.write_now(lambda c:runtime.consume_on(c,ticket,at))
        args=(ticket,grant.account_id,grant.seat,grant.binding_id)
        assert db.read_now(lambda c:runtime.validate_on(c,*args,at+9))
        db.write_now(lambda c:runtime.admit_task_on(c,*args,'task-1','chat',at,account_limit=8))
        assert not db.read_now(lambda c:runtime.validate_on(c,*args,at+10))
        assert not db.read_now(lambda c:runtime.validate_on(c,*args,at+11))
        db.write_now(lambda c:runtime.sweep_on(c,at+10))
        assert db.read_now(lambda c:c.execute("select state from pb_tasks where task_id='task-1'").fetchone()[0])=='running'
        assert db.write_now(lambda c:runtime.finish_task_on(c,first['grant_id'],'task-1','completed',at+11))
        assert not db.write_now(lambda c:runtime.finish_task_on(c,first['grant_id'],'task-1','completed',at+12))


def test_business_client_cannot_call_internal_or_admin(db):
    config={'business':{'secret':'synthetic-service-secret-32-characters','tiers':['plus'],'max_ttl':3600}}
    app=build(db,origin='https://control.test',mirror_origin='https://mirror.test',entry_key='internal-secret',clients=config)
    with TestClient(app,base_url='https://control.test') as c:
        headers={'x-mirror-client':'business','authorization':'Bearer '+config['business']['secret']}
        assert c.get('/admin',headers=headers).status_code==401
        assert c.post('/internal/account/credentials',headers=headers,json={'account_id':'a'}).status_code==403
        assert c.post('/v1/grants',json={'subject_ref':'s','tier':'plus','expires_at':clock.now()+10,'request_key':'synthetic-request-key'}).status_code==401


def test_client_api_roundtrip_without_business_server(db, at):
    config={'one':{'secret':'synthetic-secret-32-characters-long','tiers':['plus'],'max_ttl':3600},
            'two':{'secret':'another-synthetic-secret-32-characters','tiers':['plus'],'max_ttl':3600}}
    with clock.frozen(at):
        add_account(db)
        app=build(db,origin='https://control.test',mirror_origin='https://mirror.test',entry_key='internal',clients=config)
        with TestClient(app,base_url='https://control.test') as c:
            headers={'x-mirror-client':'one','authorization':'Bearer '+config['one']['secret']}
            body={'subject_ref':'opaque-subject','tier':'plus','expires_at':at+60,'request_key':'request-000000001'}
            assert c.get('/v1/capacity',headers=headers).json()=={'tiers':{'plus':{'available_accounts':1}}}
            response=c.post('/v1/grants',headers=headers,json=body)
            assert response.status_code==200
            grant=response.json();gid=grant['grant_id']
            assert c.post('/v1/grants',headers=headers,json=body).json()==grant
            wrong={'x-mirror-client':'two','authorization':'Bearer '+config['two']['secret']}
            assert c.get('/v1/grants/'+gid,headers=wrong).status_code==403
            assert c.post('/v1/grants/'+gid+'/entry',headers=headers).json()['entry_url'].startswith('https://mirror.test/enter?t=')
            renewed=c.put('/v1/grants/'+gid,headers=headers,json={'expected_expires_at':at+60,'expires_at':at+120})
            assert renewed.status_code==200 and renewed.json()['expires_at']==at+120
            assert c.delete('/v1/grants/'+gid,headers=headers).status_code==200
            assert c.delete('/v1/grants/'+gid,headers=headers).status_code==200
            assert c.post('/v1/grants/'+gid+'/entry',headers=headers).status_code==403
            assert c.put('/v1/grants/'+gid,headers=headers,json={'expected_expires_at':at+120,'expires_at':at+180}).status_code==403
            assert db.read_now(lambda con:con.execute("SELECT COUNT(*) FROM audit_events WHERE action='access.revoke'").fetchone()[0])==1


def test_subject_ban_http_auth_and_replay(db,at):
    config={'business':{'secret':'synthetic-secret-32-characters-long','tiers':['plus'],'max_ttl':3600}}
    with clock.frozen(at):
        app=build(db,origin='https://control.test',mirror_origin='https://mirror.test',entry_key='internal',clients=config)
        with TestClient(app,base_url='https://control.test') as c:
            path='/v1/subjects/synthetic-subject/ban'
            body={'request_key':'synthetic-ban-request'}
            assert c.post(path,json=body).status_code==401
            auth={'x-mirror-client':'business','authorization':'Bearer '+config['business']['secret']}
            assert c.post(path,json=body,headers=auth).json()=={'banned':True}
            assert c.post(path,json=body,headers=auth).json()=={'banned':True}
            assert c.post('/v1/subjects/another/ban',json=body,headers=auth).status_code==409


def test_expired_old_grant_cannot_renew_over_new_active_grant(db,at):
    with clock.frozen(at):
        add_account(db)
        old=db.write_now(lambda c:access.create_on(c,'one','subject','plus',at+10,'old-request',at))
        new=db.write_now(lambda c:access.create_on(c,'one','subject','plus',at+60,'new-request',at+11))
        with pytest.raises(ValueError,match='active_grant_exists'):
            db.write_now(lambda c:access.renew_on(c,'one',old['grant_id'],at+10,at+120,at+12))
        assert db.read_now(lambda c:access.get_on(c,'one',new['grant_id']))['released_at'] is None


def test_revoke_expired_grant_is_permanent(db,at):
    from mirror_control.errors import Denied
    with clock.frozen(at):
        add_account(db)
        grant=db.write_now(lambda c:access.create_on(c,'one','subject','plus',at+10,'request',at))
        db.write_now(lambda c:runtime.sweep_on(c,at+11))
        db.write_now(lambda c:access.revoke_on(c,'one',grant['grant_id'],at+12))
        with pytest.raises(Denied):
            db.write_now(lambda c:access.renew_on(c,'one',grant['grant_id'],at+10,at+120,at+13))
