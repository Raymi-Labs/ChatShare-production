import importlib.util
from pathlib import Path

import pytest
from carpool.public_drain import Draining

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account

spec=importlib.util.spec_from_file_location('drain',Path(__file__).parents[1]/'deploy/public-slots/drain.py')
ops=importlib.util.module_from_spec(spec);spec.loader.exec_module(ops)


def test_gate_survives_restart_allows_completion_and_rejects_new_work(db,at):
    with clock.frozen(at):
        add_account(db,'synthetic',at=at)
        visitor=db.write_now(lambda c:pb.create_visitor_on(c,at))
        lease=db.write_now(lambda c:pb.acquire_on(c,visitor,'plus',at))
        ticket=db.write_now(lambda c:pb.issue_on(c,visitor,lease.lease_id,at))
        grant=db.write_now(lambda c:pb.consume_on(c,ticket,at))
        def admit(name,kind='chat',continuation=False):
            return db.write_now(lambda c:pb.admit_task_on(c,grant.grant_id,grant.account_id,grant.seat,grant.binding_id,name,kind,at,account_limit=8,continuation=continuation))
        admit('before')
        assert ops.change(db.path,'synthetic-release','begin')['running_tasks']==1
        assert admit('before')==lease.lease_id
        with pytest.raises(Draining):admit('new')
        with pytest.raises(Draining):admit('new-upload','upload')
        with pytest.raises(Draining):admit('bypass-chat','chat',True)
        admit('owned-transfer','upload',True)
        with pytest.raises(ValueError,match='cannot_seal'):ops.change(db.path,'synthetic-release','seal')
        with pytest.raises(ValueError,match='another_release'):ops.change(db.path,'different','resume')
        other=db.write_now(lambda c:pb.create_visitor_on(c,at))
        with pytest.raises(Draining):db.write_now(lambda c:pb.acquire_on(c,other,'plus',at))
        assert db.write_now(lambda c:pb.acquire_on(c,visitor,'plus',at)).lease_id==lease.lease_id
        for name in ['before','owned-transfer']:
            assert db.write_now(lambda c:pb.finish_task_on(c,lease.lease_id,name,'completed',at))
        assert ops.change(db.path,'synthetic-release','seal')['phase']=='sealed'
        with pytest.raises(Draining):admit('late-transfer','upload',True)
        from carpool.db import Db
        reopened=Db(db.path)
        from carpool.public_drain import active_on
        assert reopened.read_now(active_on)
        reopened.close()
        ops.change(db.path,'synthetic-release','resume')
        assert admit('after')==lease.lease_id


async def test_gate_http_status_and_auth(db):
    from carpool.public_web import build
    from httpx import ASGITransport, AsyncClient
    app=build(db,origin='https://test',mirror_origin='https://mirror',entry_key='synthetic')
    from carpool.public_directory import register_on

    from tests.conftest import add_public_account as add_account
    add_account(db)
    db.write_now(register_on)
    ops.change(db.path,'synthetic-release','begin')
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://test') as client:
        assert (await client.post('/identity',headers={'origin':'https://test'})).status_code==204
        r=await client.post('/enter/account/1',headers={'origin':'https://test'})
        assert r.status_code==503 and r.json()['error']=='deployment_draining'
        assert r.headers['retry-after']=='30'
        assert (await client.post('/internal/tasks/start',json={})).status_code==403


def test_promotion_timeout_does_not_recreate_any_service(db, monkeypatch):
    import json
    scripts=Path(__file__).parents[1]/'deploy/public-slots'
    monkeypatch.syspath_prepend(str(scripts))
    import promote_guarded as promote
    root=db.path.parent/'production';root.mkdir()
    (root/'site-state').mkdir()

    # Use a separate actual migrated database for the release adapter.
    from carpool.db import Db
    target=Db(root/'site-state/public.sqlite3');target.migrate();target.close()
    (root/'releases').mkdir()
    for name in ['.env','compose.yml','compose.cutover.yml']:(root/name).write_text('synthetic')
    calls=[]
    sha='a'*40
    schema = target.read_now(lambda c: c.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0])
    def command(args,cwd):
        calls.append(args)
        return json.dumps([{'Id':'sha256:'+'b'*64,'Image':'sha256:'+'c'*64,'Config':{'Labels':{'org.opencontainers.image.revision':sha,'chatshare.schema_min':'19','chatshare.schema_max':str(schema)}}}])
    gate=[]
    def change(database,owner,action):
        gate.append(action);return {'running_tasks':1}
    monkeypatch.setattr(promote,'verify',lambda *args: {'synthetic':True})
    monkeypatch.setattr(promote,'run',command)
    monkeypatch.setattr(promote,'change',change)
    with pytest.raises(TimeoutError,match='no_mirror_recreation'):
        promote.promote(root,'v3.4.26',sha,['mirror'],timeout=0)
    assert gate==['begin','status','resume']
    assert not any('up' in c for c in calls)
    assert (root/'.env').read_text()=='synthetic'
