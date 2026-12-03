from carpool import allocate, conversations, seats
from tests.test_allocate import add_account, seat_them


def test_reused_seat_cannot_hydrate_previous_user(db):
    add_account(db, 'acc-1')
    seat_them(db, 'acc-1', 3, 'seat-1')
    ent = 'e_seat-1_acc-1'
    first = db.read_now(lambda c: seats.seat_on(c, ent))
    db.write_now(lambda c: conversations.claim_on(c, 'acc-1', 'seat-1', 'old-conversation'))
    db.write_now(lambda c: seats.release_on(c, ent))
    db.write_now(lambda c: allocate.assign_on(c, ent, 'plus', 3, account_id='acc-1', seat='seat-1'))
    second = db.read_now(lambda c: seats.seat_on(c, ent))
    assert second.binding_id != first.binding_id
    assert db.read_now(lambda c: conversations.owned_on(c, 'acc-1')) == {}
    assert not db.write_now(lambda c: conversations.claim_on(c, 'acc-1', 'seat-1', 'late', binding_id=first.binding_id))
    assert db.write_now(lambda c: conversations.claim_on(c, 'acc-1', 'seat-1', 'new', binding_id=second.binding_id))


def test_usage_hydrate_and_purge_do_not_cross_reused_binding(db):
    from carpool import clock, free, purge_residue
    from tests.conftest import add_account as account
    from tests.conftest import make_user
    account(db,'free',tier='free',purpose='free')
    old_user=make_user(db,'old@example.test')
    old_ent=db.write_now(lambda c:free.claim_on(c,old_user,clock.now()))
    old=db.read_now(lambda c:seats.seat_on(c,old_ent.entitlement_id))
    db.write_now(lambda c:seats.release_on(c,old_ent.entitlement_id))
    new_user=make_user(db,'new@example.test')
    new_ent=db.write_now(lambda c:free.claim_on(c,new_user,clock.now()))
    new=db.read_now(lambda c:seats.seat_on(c,new_ent.entitlement_id))
    assert new.seat==old.seat and new.binding_id!=old.binding_id
    db.write_now(lambda c:conversations.record_usage_on(c,new.account_id,new.seat,'image_gen',7,'w',binding_id=new.binding_id))
    assert db.read_now(lambda c:conversations.usage_on(c,new.account_id,scoped=True))=={(new.seat+'@'+new.binding_id,'image_gen','w'):7}
    def purge(c):
        c.execute('PRAGMA defer_foreign_keys=ON')
        return purge_residue.purge(c,[{'user_id':old_user}])
    db.write_now(purge)
    assert db.read_now(lambda c:conversations.usage_for_user_on(c,new_user))[0]['used']==7


async def test_release_outbox_survives_failure_and_database_reopen(db,monkeypatch):

    from carpool.db import Db

    from carpool import mirror
    add_account(db,'acc-1');seat_them(db,'acc-1',3,'seat-1')
    ent='e_seat-1_acc-1'
    db.write_now(lambda c:seats.release_on(c,ent))
    rows=db.read_now(lambda c:[dict(r) for r in c.execute('SELECT * FROM mirror_outbox')])
    assert len(rows)==1
    async def fail(*args):return False
    monkeypatch.setattr(mirror,'released',fail)
    assert not await mirror.flush_releases(db)
    path=db.read_now(lambda c:c.execute('PRAGMA database_list').fetchone()[2])
    other=Db(path)
    calls=[]
    async def success(*args):calls.append(args);return True
    monkeypatch.setattr(mirror,'released',success)
    assert await mirror.flush_releases(other)
    assert await mirror.flush_releases(other)
    assert len(calls)==1 and calls[0][2]==rows[0]['binding_id']
    other.close()
