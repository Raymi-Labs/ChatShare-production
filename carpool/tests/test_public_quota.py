from carpool import clock
from carpool import public_benefit as pb
from carpool import public_quota as quota
from tests.conftest import add_public_account as add_account


def test_deadline_releases_running_task_and_caps_billed_time(db, at):
    with clock.frozen(at):
        add_account(db, 'a', tier='plus')
    def seed(c):
        token = pb.create_visitor_on(c, at)
        visitor = pb._digest(token)
        seat = pb.acquire_on(c, token, 'plus', at)
        c.execute('INSERT INTO pb_quota_leases(lease_id,visitor_hash,reserved_until,started_at,deadline,document_ok) VALUES (?,?,?,?,?,1)',
                  (seat.lease_id, visitor, at, at, at+1800))
        pb.start_task_on(c, seat.lease_id, 'running-at-deadline', 'chat', at+1700)
        quota.sweep(c, at+1799, at-1)
        assert c.execute('SELECT released_at FROM pb_leases').fetchone()[0] is None
        quota.sweep(c, at+1804, at-1)
        assert tuple(c.execute('SELECT released_at,release_reason FROM pb_leases').fetchone()) == (at+1800,'quota_expired')
        assert tuple(c.execute('SELECT state,finished_at FROM pb_tasks').fetchone()) == ('cancelled',at+1800)
        assert quota.snapshot(c, visitor, at+1820, at-1)['plus']['short'] == 30*60
    db.write_now(seed)


def test_rolling_overlap_does_not_reset_at_midnight_and_newcomer_steps_down(db,at):
    with clock.frozen(at):
        add_account(db,'a',tier='pro')
    def seed(c):
        token=pb.create_visitor_on(c,at-700000)
        visitor=pb._digest(token)
        epoch=at-700000
        c.execute('INSERT INTO pb_quota_profiles VALUES (?,?,?)',(visitor,epoch,at-quota.WEEK+30))
        owner=c.execute('INSERT INTO pb_owners(visitor_hash,account_id) VALUES (?,?) RETURNING id',(visitor,'a')).fetchone()[0]
        for name,start,end in [('week',at-quota.WEEK-600,at-quota.WEEK+600),('short',at-1600,at)]:
            c.execute('INSERT INTO pb_leases(lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at,released_at) VALUES (?,?,?,?,?,?,?,?)',
                      (name,owner,visitor,'a','pro',start,start,end))
            c.execute('INSERT INTO pb_quota_leases(lease_id,visitor_hash,reserved_until,started_at,deadline) VALUES (?,?,?,?,?)',
                      (name,visitor,start,start,end))
        return visitor,epoch
    visitor,epoch=db.write_now(seed)
    before=db.read_now(lambda c:quota.snapshot(c,visitor,at,epoch,recovery=True))['pro']
    assert before['seconds']==30 and before['new_until']==at+30
    after=db.read_now(lambda c:quota.snapshot(c,visitor,at+30,epoch,recovery=True))['pro']
    assert after['new_until']==0 and after['pro_short']==0 and after['pro_long']==3230
    assert after['recover_at']==at+16800
    recovered=db.read_now(lambda c:quota.snapshot(c,visitor,after['recover_at'],epoch))['pro']
    assert recovered['seconds']==300
