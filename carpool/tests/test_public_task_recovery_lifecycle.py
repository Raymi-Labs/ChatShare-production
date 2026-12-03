"""Bounded recovery uses server time and explicit absence of local execution."""
import pytest

from carpool import clock
from carpool import public_benefit as pb
from carpool import public_recovery as recovery
from tests.conftest import add_public_account as add_account


def prepare(db, at, kind='chat'):
    with clock.frozen(at):
        add_account(db, at=at)
    token=db.write_now(lambda c:pb.create_visitor_on(c,at))
    lease=db.write_now(lambda c:pb.acquire_on(c,token,'plus',at))
    db.write_now(lambda c:pb.start_task_on(c,lease.lease_id,'task',kind,at))
    return lease


def snapshot(db, at, active=(), boot=1):
    return db.write_now(lambda c:recovery.snapshot_on(c,boot,list(active),at))

@pytest.mark.parametrize('kind,ttl',[('chat',900),('upload',1800),('research',7200)])
def test_absent_task_deadline_is_not_success_and_idempotent(db,at,kind,ttl):
    lease=prepare(db,at,kind)
    snapshot(db,at+121)
    assert snapshot(db,at+121+ttl-1)['released']==0
    assert snapshot(db,at+121+ttl)['released']==1
    assert snapshot(db,at+121+ttl+1)['released']==0
    row=db.read_now(lambda c:dict(c.execute('SELECT * FROM pb_task_recovery').fetchone()))
    assert row['released_at']==at+121+ttl and row['outcome']=='abandoned_unknown'
    assert not db.write_now(lambda c:pb.finish_task_on(c,lease.lease_id,'task','completed',at+122+ttl))
    row=db.read_now(lambda c:dict(c.execute('SELECT * FROM pb_task_recovery').fetchone()))
    assert row['late_terminal']=='completed'


def test_active_process_protects_task_beyond_total_age(db,at):
    prepare(db,at)
    snapshot(db,at+121,['task'])
    assert snapshot(db,at+86400,['task'])['released']==0
    assert db.read_now(lambda c:c.execute('SELECT state FROM pb_tasks').fetchone()[0])=='running'


def test_restart_never_resets_deadline_and_stale_generation_rejected(db,at):
    prepare(db,at)
    snapshot(db,at+121,boot=1)
    snapshot(db,at+500,boot=2)
    with pytest.raises(Exception):snapshot(db,at+1021,boot=1)
    assert snapshot(db,at+1021,boot=2)['released']==1


def test_cooldown_does_not_extend_abandonment_deadline(db,at):
    lease=prepare(db,at)
    snapshot(db,at+121)
    db.write_now(lambda c:recovery.observe_on(c,'task',lease.lease_id,'rate_limited','',at+1000))
    assert snapshot(db,at+1021)['released']==1


def test_three_404_observations_pause_reads_without_claiming_completion(db,at):
    lease=prepare(db,at)
    snapshot(db,at+121)
    for offset in (130,600,1030):
        db.write_now(lambda c:recovery.observe_on(c,'task',lease.lease_id,'not_found','',at+offset))
    row=db.read_now(lambda c:dict(c.execute('SELECT * FROM pb_task_recovery').fetchone()))
    assert row['attempts_404']==3 and row['read_paused']==1
    assert db.read_now(lambda c:c.execute('SELECT state FROM pb_tasks').fetchone()[0])=='running'


def test_admission_race_and_first_observation_grace(db,at):
    prepare(db,at)
    snapshot(db,at)
    assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_task_recovery').fetchone()[0])==0
    snapshot(db,at+121,['task'])
    assert snapshot(db,at+10000,['task'])['released']==0


def test_first_history_sample_not_progress_and_changed_exact_turn_extends(db,at):
    lease=prepare(db,at)
    snapshot(db,at+121)
    db.write_now(lambda c:recovery.observe_on(c,'task',lease.lease_id,'progress','a',at+500))
    assert db.read_now(lambda c:c.execute('SELECT deadline_at FROM pb_task_recovery').fetchone()[0])==at+1021
    db.write_now(lambda c:recovery.observe_on(c,'task',lease.lease_id,'progress','a',at+600))
    assert snapshot(db,at+1000)['released']==0
    db.write_now(lambda c:recovery.observe_on(c,'task',lease.lease_id,'progress','b',at+1001))
    assert snapshot(db,at+1021)['released']==0
    assert snapshot(db,at+1901)['released']==1


async def test_execution_and_evidence_endpoints_require_internal_auth(db,at):
    from carpool.public_web import build
    from httpx import ASGITransport, AsyncClient
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic')
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
        for path,body in [('execution-snapshot',{'boot_at':1,'active':[]}),('recovery-evidence',{'task_id':'task','lease_id':'lease','reason':'not_found'})]:
            assert (await client.post('/internal/tasks/'+path,json=body)).status_code in (401,403)


def test_batch_release_is_bounded_and_never_changes_new_tasks(db,at):
    lease=prepare(db,at)
    for i in range(10):db.write_now(lambda c:pb.start_task_on(c,lease.lease_id,'old-'+str(i),'chat',at))
    snapshot(db,at+121)
    db.write_now(lambda c:pb.start_task_on(c,lease.lease_id,'new','chat',at+1000))
    assert snapshot(db,at+1021)['released']==5
    assert snapshot(db,at+1036)['released']==5
    assert snapshot(db,at+1051)['released']==1
    assert db.read_now(lambda c:c.execute("SELECT state FROM pb_tasks WHERE task_id='new'").fetchone()[0])=='running'


def test_previous_site_migration_set_preserves_abandoned_terminal(db,at,tmp_path,monkeypatch):
    import shutil

    from carpool import db as module
    prepare(db,at);snapshot(db,at+121);snapshot(db,at+1021)
    old=tmp_path/'previous-migrations';old.mkdir()
    for path in module._MIGRATIONS.glob('*.sql'):
        if int(path.name.split('_',1)[0])<=33:shutil.copyfile(path,old/path.name)
    monkeypatch.setattr(module,'_MIGRATIONS',old)
    db.migrate()
    assert db.read_now(lambda c:c.execute('SELECT state FROM pb_tasks').fetchone()[0])=='cancelled'
    assert db.read_now(lambda c:c.execute('SELECT outcome FROM pb_task_recovery').fetchone()[0])=='abandoned_unknown'
