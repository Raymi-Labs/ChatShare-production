import pytest

from mirror_control import access, clock, commerce, enable_dedicated_public, pool_store, public_benefit, replace_paid_account
from mirror_control.errors import Denied
from tests.conftest import add_account
from tests.test_qa_seat import purchase


def test_replacement_preserves_paid_grants_and_fences_old_tickets_and_history(db, at):
    with clock.frozen(at):
        add_account(db, 'old')
        add_account(db, 'new', purpose='off')
        db.write_now(lambda c: commerce.set_policy_on(c, 'old', 'shared_5', at))
        db.write_now(lambda c: c.execute(
            "UPDATE accounts SET client_profile_source='linux-chrome' WHERE account_id='new'"))
        db.write_now(lambda c: c.execute(
            "INSERT INTO account_health(account_id,state,checked_at) VALUES ('new','ok',?)", (at,)))
        buyers = []
        for i in range(5):
            name = 'buyer-' + str(i)

            def buy(c):
                hold = commerce.reserve_on(c, client_id='business', subject_ref=name, tier='plus',
                    pool_policy='shared_5', duration_seconds=604800, request_key='reserve:'+name, at=at)
                return commerce.activate_on(c, client_id='business', reservation_id=hold['reservation_id'],
                    request_key='activate:'+name, at=at)

            buyers.append(db.write_now(buy))
        gid = buyers[0]['grant_id']
        ticket = db.write_now(lambda c: access.ticket_on(c,'business',gid,at))
        prior = db.write_now(lambda c: public_benefit.consume_on(c,ticket,at))
        db.write_now(lambda c: public_benefit.claim_on(c,'old',prior.seat,'old-chat',prior.binding_id,at))
        db.write_now(lambda c: c.execute(
            "INSERT INTO pb_tasks (task_id,lease_id,kind,state,started_at,finished_at)"
            " VALUES ('old-task',?,'chat','completed',?,?)",(gid,at,at)))
        old_claim = db.read_now(lambda c: tuple(c.execute(
            "SELECT * FROM pb_content WHERE account_id='old'").fetchone()))
        run = lambda c, **kw: replace_paid_account.replace_on(
            c,'old','new',5,at,actor='operator',**kw)
        confirmation = db.read_now(run)['confirmation']
        with pytest.raises(ValueError,match='replacement_snapshot_changed'):
            db.write_now(lambda c: run(c,confirmation='incorrect',apply=True))
        result = db.write_now(lambda c: run(c,confirmation=confirmation,apply=True))
        assert result['seats']==5
        assert db.read_now(lambda c: commerce.occupied_on(c,'new',at))==5
        assert db.read_now(lambda c: commerce.occupied_on(c,'old',at))==0
        assert db.read_now(lambda c: tuple(c.execute(
            "SELECT * FROM pb_content WHERE account_id='old'").fetchone()))==old_claim
        assert db.read_now(lambda c: c.execute(
            "SELECT account_id FROM pb_tasks JOIN pb_leases USING(lease_id) WHERE task_id='old-task'"
            ).fetchone()[0])=='old'
        assert not db.read_now(lambda c: public_benefit.validate_on(c,ticket,'old',prior.seat,prior.binding_id,at))
        for before in buyers:
            current = db.read_now(lambda c: commerce.grant_on(c,'business',before['grant_id']))
            assert current['account_id']=='new'
            assert all(current[k]==before[k] for k in ('grant_id','tier','pool_policy','expires_at','retain_until'))
        fresh = db.write_now(lambda c: access.ticket_on(c,'business',gid,at))
        moved = db.write_now(lambda c: public_benefit.consume_on(c,fresh,at))
        assert moved.account_id=='new' and moved.binding_id!=prior.binding_id
        assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM pb_content WHERE account_id='new'").fetchone()[0])==0
        with pytest.raises(ValueError,match='source_changed'):
            db.write_now(lambda c: run(c,confirmation=confirmation,apply=True))


def test_enable_public_keeps_commercial_roster_and_sets_six(db,at):
    with clock.frozen(at):
        add_account(db,'business')
        add_account(db,'public',purpose='off')
        db.write_now(lambda c: commerce.set_policy_on(c,'business','shared_5',at))
        db.write_now(lambda c: c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES ('public','ok',?)",(at,)))
        assert db.write_now(lambda c: enable_dedicated_public.enable_on(c,'public',at,apply=True))['public_capacity']==6
        public = db.read_now(lambda c: pool_store.SqliteStore(c).for_site('public').accounts())
        assert [(x.account_id,x.capacity) for x in public]==[('public',6)]
        commercial = db.read_now(lambda c: pool_store.SqliteStore(c).for_site('commercial').accounts())
        assert [x.account_id for x in commercial]==['business']
