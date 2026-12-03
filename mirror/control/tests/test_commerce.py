import pytest
from mirror_control import access, commerce, clock
from mirror_control.errors import SoldOut,Denied
from tests.conftest import add_account

def test_legacy_cannot_allocate_commercial_pool(db,at):
    with clock.frozen(at):
        add_account(db)
        account=db.read_now(lambda c:c.execute('SELECT account_id FROM accounts LIMIT 1').fetchone()[0])
        db.write_now(lambda c:commerce.set_policy_on(c,account,'shared_3',at))
        with pytest.raises(SoldOut):db.write_now(lambda c:access.create_on(c,'legacy','someone','plus',at+60,'legacy-reservation-01',at))

def test_commercial_grant_cannot_use_legacy_renewal(db,at):
    with clock.frozen(at):
        add_account(db)
        account=db.read_now(lambda c:c.execute('SELECT account_id FROM accounts LIMIT 1').fetchone()[0])
        db.write_now(lambda c:commerce.set_policy_on(c,account,'shared_5',at))
        r=db.write_now(lambda c:commerce.reserve_on(c,client_id='c',subject_ref='s',tier='plus',pool_policy='shared_5',duration_seconds=86400,request_key='reserve-request-one',at=at))
        g=db.write_now(lambda c:commerce.activate_on(c,client_id='c',reservation_id=r['reservation_id'],request_key='activate-request-one',at=at))
        with pytest.raises(ValueError,match='use_commerce'):db.write_now(lambda c:access.renew_on(c,'c',g['grant_id'],g['expires_at'],g['expires_at']+60,at))
        with pytest.raises(ValueError,match='account_occupied'):db.write_now(lambda c:commerce.set_policy_on(c,account,'exclusive',at))
        db.write_now(lambda c:access.revoke_on(c,'c',g['grant_id'],at+1))
        with pytest.raises(Denied):db.write_now(lambda c:commerce.renew_on(c,client_id='c',grant_id=g['grant_id'],duration_seconds=86400,expected_expires_at=g['expires_at'],request_key='renew-revoked-one',at=at+2))

def test_exclusive_prior_subject_requires_audited_hygiene(db,at):
    from mirror_control import slot_observability
    with clock.frozen(at):
        add_account(db)
        account=db.read_now(lambda c:c.execute('SELECT account_id FROM accounts LIMIT 1').fetchone()[0])
        db.write_now(lambda c:commerce.set_policy_on(c,account,'shared_5',at))
        def hold(subject,key,when):return db.write_now(lambda c:commerce.reserve_on(c,client_id='c',subject_ref=subject,tier='plus',pool_policy='exclusive',duration_seconds=86400,request_key=key,at=when))
        # Persist a pre-retirement exclusive grant; current sales must reject it.
        r=db.write_now(lambda c:commerce.reserve_on(c,client_id='c',subject_ref='old',tier='plus',pool_policy='shared_5',duration_seconds=86400,request_key='hold-old-subject',at=at))
        g=db.write_now(lambda c:commerce.activate_on(c,client_id='c',reservation_id=r['reservation_id'],request_key='activate-old-subject',at=at))
        def seed_old_exclusive(c):
            c.execute("UPDATE commerce_policies SET pool_policy='exclusive' WHERE account_id=?",(account,))
            c.execute("UPDATE commerce_grants SET pool_policy='exclusive' WHERE grant_id=?",(g['grant_id'],))
            c.execute('INSERT INTO commerce_exclusive_owners VALUES (?,?,?,?)',(account,'c','old',at))
        db.write_now(seed_old_exclusive)
        # Inventory purity can be checked without requiring a fresh network health sample.
        after=g['expires_at']+1
        assert db.read_now(lambda c:commerce.capacity_on(c,'c','plus','exclusive',after))['available_seats']==0
        with pytest.raises(ValueError,match='product_retired'):hold('new','hold-new-subject',after)
        with pytest.raises(ValueError,match='account_occupied'):db.write_now(lambda c:commerce.confirm_hygiene_on(c,account,'operator','Verified no history memory or connector remains',at+1))
        db.write_now(lambda c:commerce.confirm_hygiene_on(c,account,'operator','Verified no history memory or connector remains',after))
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM commerce_exclusive_owners').fetchone()[0])==0
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM commerce_hygiene_checks').fetchone()[0])==1
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==1
