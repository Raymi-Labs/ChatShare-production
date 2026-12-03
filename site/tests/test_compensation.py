import asyncio

import pytest
from chatshare_site.adapters import MirrorError
from chatshare_site.db import Database
from chatshare_site.operator import compensate


class Mirror:
    def __init__(self):self.results={};self.extensions=0;self.lose_response=False
    async def compensate(self,gid,seconds,expiry,key,actor,reason):
        if key not in self.results:
            self.extensions+=1
            self.results[key]=dict(grant_id=gid,tier='plus',pool_policy='shared_3',expires_at=expiry+seconds,retain_until=expiry+seconds+86400,released_at=None)
        if self.lose_response:
            self.lose_response=False
            raise MirrorError('mirror_unavailable')
        return self.results[key]

def setup(tmp_path):
    db=Database(tmp_path/'business.sqlite3')
    with db.transaction() as c:
        c.execute("INSERT INTO users(id,email,password_hash,verified_at,created_at) VALUES ('u','fixture@example.test','hash',1,1)")
        c.execute("INSERT INTO entitlements VALUES ('e','u','g','plus','shared_3',2000,88400,'','active',1)")
    return db,Mirror()

def run(db,mirror,**changes):
    args=dict(entitlement_id='e',seconds=100,reference='incident-1',actor='admin',reason='confirmed outage',at=1000);args.update(changes)
    return asyncio.run(compensate(db,mirror,**args))

def test_lost_response_durable_replay(tmp_path):
    db,m=setup(tmp_path);m.lose_response=True
    with pytest.raises(MirrorError):run(db,m)
    assert db.one("SELECT expires_at FROM entitlements")['expires_at']==2000
    assert db.one("SELECT state FROM compensation_intents")['state']=='pending'
    assert run(db,m)=='applied'
    assert run(db,m)=='already applied'
    assert m.extensions==1
    assert db.one("SELECT expires_at FROM entitlements")['expires_at']==2100
    assert db.one("SELECT COUNT(*) AS n FROM audit WHERE action='compensation.applied'")['n']==1
    with pytest.raises(ValueError,match='conflict'):run(db,m,seconds=200)

def test_concurrent_renewal_is_never_rolled_back(tmp_path):
    db,m=setup(tmp_path);m.lose_response=True
    with pytest.raises(MirrorError):run(db,m)
    with db.transaction() as c:c.execute('UPDATE entitlements SET expires_at=9000,retain_until=95400')
    run(db,m)
    assert db.one('SELECT expires_at FROM entitlements')['expires_at']==9000

def test_invalid_remote_response_keeps_pending(tmp_path):
    db,m=setup(tmp_path)
    async def bad(*args):return {'grant_id':'other'}
    m.compensate=bad
    with pytest.raises(ValueError,match='mismatch'):run(db,m)
    assert db.one('SELECT state FROM compensation_intents')['state']=='pending'
    assert db.one('SELECT expires_at FROM entitlements')['expires_at']==2000

def test_management_expected_expiry_is_checked_in_intent_transaction(tmp_path):
    db,m=setup(tmp_path)
    with pytest.raises(ValueError,match='changed'):
        run(db,m,expected_expires_at=1999)
    assert m.extensions==0
    assert db.one('SELECT expires_at FROM entitlements')['expires_at']==2000
    assert run(db,m,expected_expires_at=2000)=='applied'
