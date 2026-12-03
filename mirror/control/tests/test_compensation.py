import pytest
from mirror_control import access, clock, commerce
from mirror_control.errors import Denied, SoldOut

from tests.conftest import add_account


def grant(db,at,duration=604800):
    add_account(db)
    db.write_now(lambda c:commerce.set_policy_on(c,'acc-1','shared_3',at))
    r=db.write_now(lambda c:commerce.reserve_on(c,client_id='c',subject_ref='s',tier='plus',pool_policy='shared_3',duration_seconds=duration,request_key='reserve-compensation',at=at))
    return db.write_now(lambda c:commerce.activate_on(c,client_id='c',reservation_id=r['reservation_id'],request_key='activate-compensation',at=at))

def comp(db,g,at,**overrides):
    args=dict(client_id='c',grant_id=g['grant_id'],seconds=3600,expected_expires_at=g['expires_at'],request_key='compensation-key',operator='admin',reason='confirmed outage',at=at)
    args.update(overrides)
    return db.write_now(lambda c:commerce.compensate_on(c,**args))

def test_compensation_replay_retention_and_conflicts(db,at):
    with clock.frozen(at):
        g=grant(db,at);r=comp(db,g,at)
        assert r['account_id']==g['account_id'] and r['pool_policy']==g['pool_policy']
        assert r['expires_at']==g['expires_at']+3600
        assert r['retain_until']-r['expires_at']==86400
        assert comp(db,g,at+100,max_ttl=1)==r # Replay must precede current TTL policy check.
        with pytest.raises(ValueError,match='idempotency_conflict'):comp(db,g,at,seconds=7200)
        with pytest.raises(ValueError,match='grant_changed'):comp(db,g,at,request_key='other-key')
        assert db.read_now(lambda c:c.execute("SELECT count(*) FROM audit_events WHERE action='commerce.compensate'").fetchone()[0])==1

def test_revoked_denied_and_capacity_rechecked(db,at,monkeypatch):
    with clock.frozen(at):
        g=grant(db,at)
        db.write_now(lambda c:access.revoke_on(c,'c',g['grant_id'],at+1))
        with pytest.raises(Denied):comp(db,g,at+2)

def test_expired_full_and_expired_recovery(db,at,monkeypatch):
    with clock.frozen(at):
        g=grant(db,at);later=g['expires_at']+5
        monkeypatch.setattr(commerce,'_candidates',lambda *a,**k:[{'account_id':g['account_id']}])
        monkeypatch.setattr(commerce,'occupied_on',lambda *a,**k:3)
        with pytest.raises(SoldOut):comp(db,g,later)
        monkeypatch.setattr(commerce,'occupied_on',lambda *a,**k:0)
        r=comp(db,g,later)
        assert r['expires_at']==later+3600 and r['released_at'] is None
        assert r['retain_until']-r['expires_at']==86400

def test_compensation_client_scope_and_ttl(db,at):
    with clock.frozen(at):
        g=grant(db,at)
        with pytest.raises(Denied):comp(db,g,at,client_id='foreign')
        with pytest.raises(Denied):comp(db,g,at,max_ttl=1)
        assert db.read_now(lambda c:commerce.grant_on(c,'c',g['grant_id']))==g

def test_compensation_api_authenticated_and_redacted(db,at):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from mirror_control.access_web import install
    with clock.frozen(at):
        g=grant(db,at);app=FastAPI()
        install(app,db,'https://control.test','https://mirror.test',{'c':dict(secret='x'*32,tiers=['plus'],max_ttl=2592000)})
        with TestClient(app) as client:
            path='/v1/grants/'+g['grant_id']+'/compensate'
            body=dict(seconds=3600,expected_expires_at=g['expires_at'],request_key='compensation-api-test',operator='admin',reason='confirmed outage')
            assert client.post(path,json=body).status_code==401
            headers={'x-mirror-client':'c','authorization':'Bearer '+'x'*32}
            first=client.post(path,json=body,headers=headers)
            assert first.status_code==200
            assert 'account_id' not in first.json()
            assert first.json()==client.post(path,json=body,headers=headers).json()
