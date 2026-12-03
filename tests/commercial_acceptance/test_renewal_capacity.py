"""Original-account renewal preflight and bounded reservation regression."""
import pytest
from test_mirror_commerce import activate, configure, reserve


def expired(db, commerce, now, refresh):
    configure(db,commerce,now)
    db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id<>'five'"))
    grant=activate(db,commerce,reserve(db,commerce,now),now)
    at=now+86401
    refresh(db,at)
    db.write_now(lambda c:commerce.runtime.sweep_on(c,at))
    db.write_now(lambda c:commerce.release_empty_on(c,at))
    return grant,at


def test_released_empty_original_can_be_renewed(commerce,mirror_db,now,refresh_slot_observation):
    g,at=expired(mirror_db,commerce,now,refresh_slot_observation)
    state=mirror_db.read_now(lambda c:commerce.renewal_availability_on(c,'business',g['grant_id'],at))
    assert state['status']=='renewable_same_account'
    assert state['released']
    renewed=mirror_db.write_now(lambda c:commerce.renew_on(c,client_id='business',grant_id=g['grant_id'],duration_seconds=86400,expected_expires_at=g['expires_at'],request_key='renew-empty-original',at=at))
    assert renewed['grant_id']==g['grant_id']
    assert renewed['account_id']==g['account_id']
    assert renewed['expires_at']==at+86400


def test_released_full_original_is_not_renewable(commerce,mirror_db,now,refresh_slot_observation):
    g,at=expired(mirror_db,commerce,now,refresh_slot_observation)
    for i in range(5):reserve(mirror_db,commerce,at,subject=f'new-{i}',key=f'new-occupant-hold-{i}')
    state=mirror_db.read_now(lambda c:commerce.renewal_availability_on(c,'business',g['grant_id'],at))
    assert state['status']=='released_occupied'
    assert not state['same_account_recoverable']


def hold(db,commerce,g,at,key='renewal-reserve-key'):
    return db.write_now(lambda c:commerce.reserve_renewal_on(c,client_id='business',grant_id=g['grant_id'],duration_seconds=86400,expected_expires_at=g['expires_at'],request_key=key,at=at))


def test_hold_survives_retry_and_cancel_releases_capacity(commerce,mirror_db,now,refresh_slot_observation):
    g,at=expired(mirror_db,commerce,now,refresh_slot_observation)
    r=hold(mirror_db,commerce,g,at)
    again=hold(mirror_db,commerce,g,at+10)
    assert again['reservation_id']==r['reservation_id']
    assert again['reserved_until']==at+900
    assert mirror_db.read_now(lambda c:commerce.occupied_on(c,'five',at))==1
    mirror_db.write_now(lambda c:commerce.cancel_on(c,'business',r['reservation_id'],at))
    assert mirror_db.read_now(lambda c:commerce.occupied_on(c,'five',at))==0
    with pytest.raises(ValueError,match='reservation_cancelled'):activate(mirror_db,commerce,r,at,key='cancelled-renewal-activate')


def test_held_last_seat_cannot_be_taken_by_new_purchase(commerce,mirror_db,now,refresh_slot_observation):
    from mirror_control.errors import SoldOut
    g,at=expired(mirror_db,commerce,now,refresh_slot_observation)
    for i in range(4):reserve(mirror_db,commerce,at,subject=f'occupant-{i}',key=f'occupant-hold-key-{i}')
    r=hold(mirror_db,commerce,g,at)
    with pytest.raises(SoldOut):reserve(mirror_db,commerce,at,subject='too-late',key='too-late-reserve-key')
    renewed=activate(mirror_db,commerce,r,at+2,key='renewal-activate-key')
    assert renewed['grant_id']==g['grant_id']
    assert renewed['expires_at']==at+2+86400
    assert activate(mirror_db,commerce,r,at+3,key='renewal-activate-key')==renewed
    assert mirror_db.read_now(lambda c:commerce.occupied_on(c,'five',at+3))==5


def test_active_renewal_hold_does_not_double_count(commerce,mirror_db,now):
    configure(mirror_db,commerce,now)
    mirror_db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id<>'five'"))
    g=activate(mirror_db,commerce,reserve(mirror_db,commerce,now),now)
    for i in range(4):reserve(mirror_db,commerce,now,subject=f'occupant-{i}',key=f'occupant-hold-key-{i}')
    r=hold(mirror_db,commerce,g,now)
    assert mirror_db.read_now(lambda c:commerce.occupied_on(c,'five',now))==5
    renewed=activate(mirror_db,commerce,r,now+1,key='renewal-activate-key')
    assert renewed['expires_at']==g['expires_at']+86400
    assert mirror_db.read_now(lambda c:commerce.occupied_on(c,'five',now+1))==5


def test_expired_hold_cannot_displace_new_users(commerce,mirror_db,now,refresh_slot_observation):
    from mirror_control.errors import SoldOut
    g,at=expired(mirror_db,commerce,now,refresh_slot_observation)
    r=hold(mirror_db,commerce,g,at)
    later=at+901;refresh_slot_observation(mirror_db,later)
    for i in range(5):reserve(mirror_db,commerce,later,subject=f'occupant-{i}',key=f'occupant-hold-key-{i}')
    with pytest.raises(SoldOut):activate(mirror_db,commerce,r,later,key='late-renewal-activate')
    assert mirror_db.read_now(lambda c:commerce.grant_on(c,'business',g['grant_id']))['expires_at']==g['expires_at']


def test_two_renewals_compete_atomically_for_last_seat(commerce,mirror_db,now,refresh_slot_observation):
    from concurrent.futures import ThreadPoolExecutor
    configure(mirror_db,commerce,now)
    mirror_db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id<>'five'"))
    grants=[activate(mirror_db,commerce,reserve(mirror_db,commerce,now,subject=f'old-{i}',key=f'old-reserve-key-{i}'),now,key=f'old-activate-key-{i}') for i in range(2)]
    at=now+86401;refresh_slot_observation(mirror_db,at)
    for i in range(4):reserve(mirror_db,commerce,at,subject=f'new-{i}',key=f'new-reserve-key-{i}')
    def claim(i):
        try:hold(mirror_db,commerce,grants[i],at,key=f'renewal-race-key-{i}');return True
        except ValueError as exc:
            assert str(exc)=='renewal_original_account_occupied';return False
        finally:mirror_db.close()
    with ThreadPoolExecutor(max_workers=2) as pool:assert sum(pool.map(claim,range(2)))==1


def test_site_rollback_can_finish_new_renewal_hold(commerce,mirror_db,now,refresh_slot_observation):
    g,at=expired(mirror_db,commerce,now,refresh_slot_observation)
    for i in range(4):reserve(mirror_db,commerce,at,subject=f'occupant-{i}',key=f'occupant-hold-key-{i}')
    r=hold(mirror_db,commerce,g,at,key='reserve:synthetic-order')
    renewed=mirror_db.write_now(lambda c:commerce.renew_on(c,client_id='business',grant_id=g['grant_id'],duration_seconds=86400,expected_expires_at=g['expires_at'],request_key='activate:synthetic-order',at=at))
    assert renewed['expires_at']==at+86400
    assert mirror_db.read_now(lambda c:commerce.get_reservation_on(c,'business',r['reservation_id'],at))['state']=='activated'
