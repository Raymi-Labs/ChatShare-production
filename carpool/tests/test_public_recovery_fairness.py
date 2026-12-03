"""Recovery reaches later pages; unknown occupancy is never called success."""
import pytest

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


def seed(db, at):
    add_account(db)
    visitor = db.write_now(lambda c: pb.create_visitor_on(c, at))
    return db.write_now(lambda c: pb.acquire_on(c, visitor, 'plus', at))


def test_keyset_reaches_later_tasks_when_oldest_hundred_remain(db, at):
    with clock.frozen(at):
        lease = seed(db, at)
        def setup(c):
            for i in range(205):
                pb.start_task_on(c, lease.lease_id, f'task-{i:03}', 'chat', at)
            c.execute("UPDATE pb_tasks SET conversation_id='known'")
        db.write_now(setup)
        seen, after = [], None
        while True:
            page = db.read_now(lambda c: pb.pending_tasks_on(c, after=after))
            if not page:
                break
            seen.extend(t['task_id'] for t in page)
            after = (page[-1]['started_at'], page[-1]['task_id'])
        assert seen == [f'task-{i:03}' for i in range(205)]


def test_unknown_release_requires_fresh_restart_fence_and_preserves_rows(db, at):
    with clock.frozen(at):
        lease = seed(db, at)
        def setup(c):
            for key in ('old','known','new'):
                pb.start_task_on(c, lease.lease_id, key, 'chat', at + (20 if key == 'new' else 0))
            c.execute("UPDATE pb_tasks SET message_id='reply' WHERE task_id='known'")
        db.write_now(setup)
        with pytest.raises(pb.Denied):
            db.write_now(lambda c: pb.abandon_unknown_on(c,'old',at,'operator','reviewed',at+30))
        db.write_now(lambda c: pb.recovery_seen_on(c,at+10,at+30))
        for key, started in [('known',at),('new',at+20)]:
            with pytest.raises(pb.Denied):
                db.write_now(lambda c: pb.abandon_unknown_on(c,key,started,'operator','reviewed',at+30))
        with pytest.raises(pb.Denied):
            db.write_now(lambda c: pb.abandon_unknown_on(c,'old',at,'operator','reviewed',at+151))
        db.write_now(lambda c: pb.abandon_unknown_on(c,'old',at,'operator','reviewed',at+30))
        assert db.read_now(lambda c:c.execute("SELECT state FROM pb_tasks WHERE task_id='old'").fetchone()[0]) == 'cancelled'
        audit = db.read_now(lambda c:c.execute("SELECT detail FROM audit_events WHERE action='public.task.abandon'").fetchone()[0])
        assert 'UNKNOWN' in audit and 'reviewed' in audit
        with pytest.raises(pb.Denied):
            db.write_now(lambda c: pb.abandon_unknown_on(c,'old',at,'operator','reviewed',at+31))
        assert db.read_now(lambda c:c.execute("SELECT COUNT(*) FROM pb_tasks").fetchone()[0]) == 3


def test_future_and_stale_observer_cannot_authorize_release_and_migration_repeats(db, at):
    db.migrate()
    assert not db.write_now(lambda c: pb.recovery_seen_on(c,at+1,at))
    assert db.read_now(lambda c:pb.recovery_observer_on(c,at)) is None
    assert db.write_now(lambda c:pb.recovery_seen_on(c,at-1,at))
    assert db.read_now(lambda c:pb.recovery_observer_on(c,at+121)) is None
    assert db.read_now(lambda c:pb.recovery_observer_on(c,at-1)) is None


async def test_admin_unknown_release_auth_csrf_confirmation_and_race(db, at):
    from carpool.public_web import build
    from httpx import ASGITransport, AsyncClient

    from carpool import admins, csrf
    with clock.frozen(at):
        lease = seed(db, at)
        db.write_now(lambda c:pb.start_task_on(c,lease.lease_id,'old','chat',at-10))
        db.write_now(lambda c:admins.create_on(c,'operator','synthetic-password'))
        app = build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            assert (await client.get('/admin/tasks')).status_code == 401
            assert (await client.get('/internal/tasks/pending?mirror_boot='+str(at-1))).status_code in (401,403)
            assert db.read_now(lambda c:pb.recovery_observer_on(c,at)) is None
            response = await client.get('/internal/tasks/pending',params={'mirror_boot':at-1},headers={'x-carpool-key':'synthetic-key'})
            assert response.status_code == 200
            headers = {'origin':'https://public.test'}
            await client.post('/admin/login',data={'username':'operator','password':'synthetic-password'},headers=headers)
            page = await client.get('/admin/tasks')
            assert page.status_code == 200 and '状态未知' in page.text and '上游' in page.text
            data = {'started_at':at-10,'reason':'checked restart'}
            path = '/admin/tasks/old/abandon'
            assert (await client.post(path,data=data,headers=headers)).status_code == 403
            data['csrf_token'] = csrf.token_for(client.cookies[admins.COOKIE])
            assert (await client.post(path,data=data,headers=headers)).status_code == 422
            data['confirm'] = 'abandon_unknown'
            assert (await client.post(path,data=data,headers=headers)).status_code == 303
            assert (await client.post(path,data=data,headers=headers)).status_code == 409


def test_reference_race_blocks_abandon_and_inventory_does_not_assert_upstream_running(db, at):
    with clock.frozen(at):
        lease = seed(db,at)
        db.write_now(lambda c:pb.start_task_on(c,lease.lease_id,'file-task','upload',at-20))
        db.write_now(lambda c:pb.recovery_seen_on(c,at-10,at))
        row = db.read_now(lambda c:pb.task_recovery_rows_on(c,at))[0]
        assert row['can_abandon'] and row['recovery_status'] == '状态未知'
        db.write_now(lambda c:c.execute("INSERT INTO pb_task_files VALUES ('file-task','owned-file')"))
        with pytest.raises(pb.Denied):
            db.write_now(lambda c:pb.abandon_unknown_on(c,'file-task',at-20,'operator','reviewed',at))
        row = db.read_now(lambda c:pb.task_recovery_rows_on(c,at))[0]
        assert not row['can_abandon'] and row['recovery_status'] == '待核验'
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM audit_events WHERE action=?',('public.task.abandon',)).fetchone()[0]) == 0
