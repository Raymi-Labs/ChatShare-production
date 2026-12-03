import sqlite3

from carpool.public_load import recent_on

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


def logs(db, rows):
    with sqlite3.connect(str(db.path)+'.telemetry') as c:
        c.execute('CREATE TABLE IF NOT EXISTS log_events(at INTEGER,source TEXT,event TEXT,account_id TEXT)')
        c.executemany('INSERT INTO log_events VALUES (?,?,?,?)',rows)


def test_counts_only_actual_upstream_and_exact_windows(db,at):
    logs(db,[(at-5,'mirror','upstream.response','a'),(at-100,'mirror','upstream.response','a'),
        (at-301,'mirror','upstream.response','a'),(at,'mirror','http.response','b'),
        (at,'carpool','upstream.response','b'),(at+1,'mirror','upstream.response','b')])
    assert db.read_now(lambda c:recent_on(c,at))=={'a':(1,2)}
    assert db.read_now(lambda c:recent_on(c,at+400)) is None


def test_traffic_precedes_seat_count_and_held_lease_stays(db,at):
    with clock.frozen(at):
        add_account(db,'busy');add_account(db,'quiet')
        first=db.write_now(lambda c:pb.create_visitor_on(c,at))
        lease=db.write_now(lambda c:pb.acquire_on(c,first,'plus',at,account_id='quiet'))
        logs(db,[(at,'mirror','upstream.response','busy')]*20)
        who=db.write_now(lambda c:pb.create_visitor_on(c,at))
        chosen=db.write_now(lambda c:pb.acquire_on(c,who,'plus',at))
        assert chosen.account_id=='quiet'
        logs(db,[(at,'mirror','upstream.response','quiet')]*30)
        assert db.write_now(lambda c:pb.acquire_on(c,who,'plus',at)).lease_id==chosen.lease_id
        assert db.write_now(lambda c:pb.acquire_on(c,first,'plus',at)).lease_id==lease.lease_id


def test_queue_uses_same_traffic_policy(db,at):
    from carpool import public_queue as q
    with clock.frozen(at):
        add_account(db,'a');add_account(db,'b')
        logs(db,[(at,'mirror','upstream.response','a')]*10)
        db.write_now(lambda c:q.request_on(c,'fixture@example.test','plus','fixture','key',at))
        # request_on returns the existing queue shape; obtain its durable identifier.
        id=db.read_now(lambda c:c.execute('SELECT id FROM pb_queue').fetchone()[0])
        db.write_now(lambda c:q.confirm_on(c,id,at))
        db.write_now(lambda c:q.reserve_on(c,at))
        assert db.read_now(lambda c:c.execute('SELECT account_id FROM pb_queue').fetchone()[0])=='b'
