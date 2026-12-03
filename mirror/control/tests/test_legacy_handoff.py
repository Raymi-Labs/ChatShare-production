import sqlite3

import pytest
from mirror_control import clock, commerce, public_benefit
from mirror_control.legacy_handoff import import_ownership

from tests.conftest import add_account


@pytest.fixture
def handoff(db,tmp_path,at):
    with clock.frozen(at):
        add_account(db)
        db.write_now(lambda c:commerce.set_policy_on(c,'acc-1','shared_3',at))
        r=db.write_now(lambda c:commerce.reserve_on(c,client_id='business',subject_ref='u-old',tier='plus',pool_policy='shared_3',duration_seconds=86400,request_key='reserve-legacy-owner',at=at))
        g=db.write_now(lambda c:commerce.activate_on(c,client_id='business',reservation_id=r['reservation_id'],request_key='activate-legacy-owner',at=at))
    path=tmp_path/'legacy.db'
    with sqlite3.connect(path) as c:
        c.executescript('''CREATE TABLE users(user_id TEXT PRIMARY KEY);
          CREATE TABLE entitlements(entitlement_id TEXT PRIMARY KEY,user_id TEXT,tier TEXT,seats INTEGER,ends_at INTEGER,retained_until INTEGER);
          CREATE TABLE seat_bindings(id INTEGER PRIMARY KEY,entitlement_id TEXT,account_id TEXT,seat TEXT,state TEXT);
          CREATE TABLE conversations(conv_id TEXT,user_id TEXT,account_id TEXT,seat TEXT,binding_id TEXT,mode TEXT,created_at INTEGER);
          INSERT INTO users VALUES ('u-old'),('other');''')
        c.execute('INSERT INTO entitlements VALUES (?,?,?,?,?,?)',('e-old','u-old','plus',3,g['expires_at'],g['retain_until']))
        c.execute("INSERT INTO seat_bindings VALUES (1,'e-old','acc-1','s-1','active')")
        c.executemany('INSERT INTO conversations VALUES (?,?,?,?,?,?,?)',[
          ('old-chat','u-old','acc-1','s-1','b-1','writable',at-100),
          ('foreign-chat','other','acc-1','s-2','b-2','writable',at-50)])
    mapping=dict(client_id='business',subject_ref='u-old',grant_id=g['grant_id'],source_user_id='u-old',source_entitlement_id='e-old',source_account_id='acc-1')
    return path,mapping

def run(db,handoff,at,**kw):
    path,m=handoff
    return import_ownership(db,path,[m],actor='test-operator',at=at,**kw)

def test_dry_run_apply_idempotence_and_hydration(db,handoff,at):
    assert run(db,handoff,at)=={'checked':1,'new':1,'applied':False}
    assert db.read_now(lambda c:c.execute('select count(*) from pb_content').fetchone()[0])==0
    assert run(db,handoff,at,apply=True)['new']==1
    assert run(db,handoff,at,apply=True)['new']==0
    snapshot=db.read_now(lambda c:public_benefit.snapshot_on(c,'acc-1'))
    assert list(snapshot['owned'])==['old-chat']
    owner=db.read_now(lambda c:c.execute('select owner_id from pb_leases where lease_id=?',(handoff[1]['grant_id'],)).fetchone()[0])
    assert snapshot['owned']['old-chat']==f'pb-{owner}@b-{owner}'

@pytest.mark.parametrize('sql',[
 "UPDATE conversations SET user_id='other' WHERE conv_id='old-chat'",
 "UPDATE conversations SET binding_id='b-2' WHERE conv_id='old-chat'",
 "UPDATE conversations SET mode='readonly' WHERE conv_id='old-chat'",
 "UPDATE seat_bindings SET account_id='different' WHERE id=1",
 "UPDATE entitlements SET seats=5",
 "UPDATE entitlements SET ends_at=ends_at+1",
 "UPDATE entitlements SET retained_until=retained_until+1",
 "INSERT INTO conversations VALUES ('old-chat','other','acc-1','s-2','b-2','writable',0)"
])
def test_inconsistent_source_rejected_without_partial_writes(db,handoff,at,sql):
    with sqlite3.connect(handoff[0]) as c:c.execute(sql)
    with pytest.raises(ValueError):run(db,handoff,at,apply=True)
    assert db.read_now(lambda c:c.execute('select count(*) from pb_content').fetchone()[0])==0

def test_foreign_grant_and_account_rejected(db,handoff,at):
    handoff[1]['subject_ref']='other'
    with pytest.raises(ValueError):run(db,handoff,at,apply=True)

def test_existing_other_owner_is_never_overwritten(db,handoff,at):
    def seed(c):
        c.execute("INSERT INTO pb_visitors VALUES ('other',0)")
        owner=c.execute("INSERT INTO pb_owners(visitor_hash,account_id) VALUES ('other','acc-1')").lastrowid
        c.execute("INSERT INTO pb_content VALUES ('acc-1','old-chat',?,0)",(owner,))
    db.write_now(seed)
    with pytest.raises(ValueError):run(db,handoff,at,apply=True)
    assert db.read_now(lambda c:c.execute('select visitor_hash from pb_owners join pb_content on pb_owners.id=pb_content.owner_id').fetchone()[0])=='other'

def test_batch_failure_is_atomic(db,handoff,at):
    path,m=handoff
    bad=dict(m,grant_id='absent')
    with pytest.raises(ValueError):import_ownership(db,path,[m,bad],actor='operator',at=at,apply=True)
    assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_content').fetchone()[0])==0
    assert db.read_now(lambda c:c.execute("SELECT COUNT(*) FROM audit_events WHERE action='migration.ownership'").fetchone()[0])==0

def test_source_snapshot_never_modified(db,handoff,at):
    before=handoff[0].read_bytes()
    run(db,handoff,at,apply=True)
    assert handoff[0].read_bytes()==before
    assert db.read_now(lambda c:c.execute("SELECT COUNT(*) FROM audit_events WHERE action='migration.ownership'").fetchone()[0])==1
    run(db,handoff,at,apply=True)
    assert db.read_now(lambda c:c.execute("SELECT COUNT(*) FROM audit_events WHERE action='migration.ownership'").fetchone()[0])==1

def test_hydrated_content_is_private_to_migrated_identity(db,handoff,at,tmp_path,monkeypatch):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from mirror.seats import SeatBook
    run(db,handoff,at,apply=True)
    snapshot=db.read_now(lambda c:public_benefit.snapshot_on(c,'acc-1'))
    book=SeatBook(str(tmp_path/'book.json'))
    book.merge(snapshot['owned'],snapshot['released'],snapshot['bindings'])
    scope=snapshot['owned']['old-chat']
    assert book.owns('old-chat',scope)
    assert not book.owns('old-chat','pb-999@b-999')
    assert not book.owns('foreign-chat',scope)
