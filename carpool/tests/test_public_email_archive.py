"""Archive outlives ephemeral queue rows and never invents confirmation."""
import pytest
from carpool.errors import Denied

from carpool import public_queue as q
from tests.test_public_queue import KEY, join


def rows(db):
    return db.read_now(lambda c:[dict(r) for r in c.execute('SELECT * FROM pb_email_archive')])


def test_unconfirmed_dedup_and_cleanup_preserve_archive(db,at):
    join(db,at,'A@EXAMPLE.TEST',confirm=False)
    join(db,at+1,'a@example.test',confirm=False)
    assert len(rows(db))==1
    assert rows(db)[0]['confirmed_at'] is None
    assert rows(db)[0]['first_submitted_at']==at
    assert rows(db)[0]['last_submitted_at']==at+1
    db.write_now(lambda c:q.reap_on(c,at+3*86400))
    assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_queue').fetchone()[0])==0
    assert len(rows(db))==1


def test_confirmation_and_cancellation_are_preserved_without_deleting_contact(db,at):
    id=join(db,at)
    db.write_now(lambda c:q.cancel_on(c,id,at+1))
    db.write_now(lambda c:q.reap_on(c,at+3*86400))
    assert rows(db)[0]['confirmed_at']==at
    assert rows(db)[0]['last_cancelled_at']==at+1
    assert rows(db)[0]['notice_version']=='queue_and_service_v1'


def test_invalid_input_not_archived(db,at):
    with pytest.raises(Denied):
        db.write_now(lambda c:q.request_on(c,'invalid','plus','source',KEY,at))
    assert rows(db)==[]


def test_backfill_distinguishes_original_notice(db,at):
    import sqlite3
    from pathlib import Path
    c=sqlite3.connect(':memory:')
    migrations=Path(q.__file__).with_name('migrations')
    c.executescript((migrations/'0029_public_queue.sql').read_text())
    c.execute("INSERT INTO pb_queue(id,email,tier,state,created_at,confirmed_at,expires_at,mail_next) VALUES ('a','old@example.test','plus','cancelled',10,11,12,10)")
    c.executescript((migrations/'0030_public_email_archive.sql').read_text())
    assert c.execute('SELECT * FROM pb_email_archive').fetchone()==('old@example.test','plus',10,10,11,12,'queue_only')
    c.execute('DELETE FROM pb_queue')
    assert c.execute('SELECT count(*) FROM pb_email_archive').fetchone()[0]==1
