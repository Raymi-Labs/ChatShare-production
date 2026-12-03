"""TC02/04/06: transactional capacity, grant idempotency and expiration semantics."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

POLICIES = [('five','shared_5',5),('three','shared_3',3),('one','exclusive',1)]

def configure(db, module, now):
    for account, policy, _ in POLICIES:
        db.write_now(lambda c, a=account, p=policy: module.set_policy_on(c,a,p,now))
    db.write_now(lambda c: module.set_policy_on(c,'pro-five','shared_5',now))

def reserve(db, module, now, subject='alice', policy='shared_5', key='reservation-request-0001', duration=86400):
    return db.write_now(lambda c: module.reserve_on(c,client_id='business',subject_ref=subject,tier='plus',pool_policy=policy,duration_seconds=duration,request_key=key,at=now))

def activate(db,module,reservation,now,key='activation-request-0001'):
    return db.write_now(lambda c: module.activate_on(c,client_id='business',reservation_id=reservation['reservation_id'],request_key=key,at=now))

@pytest.mark.parametrize('account,policy,limit',POLICIES[:2])
def test_pool_binding_limit_is_not_online_limit(commerce,mirror_db,now,account,policy,limit):
    from mirror_control.errors import SoldOut
    configure(mirror_db,commerce,now)
    mirror_db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id<>?",(account,)))
    reservations=[reserve(mirror_db,commerce,now,subject=f'user-{i}',policy=policy,key=f'hold-{policy}-{i:05}') for i in range(limit)]
    assert {r['account_id'] for r in reservations} == {account}
    with pytest.raises(SoldOut):
        reserve(mirror_db,commerce,now,subject='overflow',policy=policy,key='overflow-reservation')
    for i,r in enumerate(reservations):
        g=activate(mirror_db,commerce,r,now+10,key=f'activate-{policy}-{i:04}')
        assert g['expires_at']==now+10+86400
    with pytest.raises(SoldOut):
        reserve(mirror_db,commerce,now+11,subject='still-full',policy=policy,key='still-full-request')


def test_duplicate_reservation_and_activation_do_not_extend_or_double_occupy(commerce,mirror_db,now):
    configure(mirror_db,commerce,now)
    a=reserve(mirror_db,commerce,now)
    b=reserve(mirror_db,commerce,now+5)
    assert a['reservation_id']==b['reservation_id']
    assert a['reserved_until']==now+900
    first=activate(mirror_db,commerce,a,now+20)
    repeated=activate(mirror_db,commerce,a,now+100)
    assert first['grant_id']==repeated['grant_id']
    assert repeated['expires_at']==now+20+86400
    assert mirror_db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==1


def test_changed_payload_cannot_reuse_idempotency_key(commerce,mirror_db,now):
    configure(mirror_db,commerce,now)
    reserve(mirror_db,commerce,now)
    with pytest.raises(ValueError,match='idempotency_conflict'):
        reserve(mirror_db,commerce,now,duration=604800)


def test_subject_cannot_lock_same_tier_with_unbounded_new_request_keys(commerce,mirror_db,now):
    configure(mirror_db,commerce,now)
    first=reserve(mirror_db,commerce,now)
    second=reserve(mirror_db,commerce,now,key='second-request-key-0001')
    assert first['reservation_id']==second['reservation_id']
    for i in range(4):
        reserve(mirror_db,commerce,now,subject=f'other-{i}',key=f'other-request-key-{i}')


def test_twenty_requests_for_last_shared_seat_allocate_once(commerce,mirror_db,now):
    from mirror_control.errors import SoldOut
    configure(mirror_db,commerce,now)
    mirror_db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id<>'three'"))
    for i in range(2):reserve(mirror_db,commerce,now,subject=f'existing-{i}',policy='shared_3',key=f'existing-hold-{i}')
    barrier=Barrier(20)
    def run(i):
        barrier.wait(timeout=15)
        try:
            reserve(mirror_db,commerce,now,subject=f'user-{i}',policy='shared_3',key=f'race-request-key-{i}')
            return True
        except SoldOut:
            return False
        finally:
            mirror_db.close()
    with ThreadPoolExecutor(max_workers=20) as pool:
        assert sum(pool.map(run,range(20)))==1


@pytest.mark.parametrize('duration,retention',[(86400,0),(604800,86400),(2592000,259200)])
def test_expiry_access_and_inventory_retention_are_separate(commerce,mirror_db,now,duration,retention,refresh_slot_observation):
    from mirror_control import access
    from mirror_control.errors import Denied, SoldOut
    configure(mirror_db,commerce,now)
    mirror_db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id<>'three'"))
    grants=[]
    for i in range(3):
        r=reserve(mirror_db,commerce,now,subject=f'retention-{i}',policy='shared_3',duration=duration,key=f'retention-hold-{i}')
        grants.append(activate(mirror_db,commerce,r,now+1,key=f'retention-activate-{i}'))
    g=grants[0];expires=now+1+duration
    assert g['expires_at']==expires and g['retain_until']==expires+retention
    with pytest.raises(Denied):
        mirror_db.write_now(lambda c:access.ticket_on(c,'business',g['grant_id'],expires))
    refresh_slot_observation(mirror_db,expires+1)
    if retention:
        with pytest.raises(SoldOut):
            reserve(mirror_db,commerce,expires+1,subject='next',policy='shared_3',key='retained-seat-request')
    released_at=expires+retention+1
    refresh_slot_observation(mirror_db,released_at)
    assert mirror_db.read_now(lambda c:commerce.occupied_on(c,'three',released_at))==0
    next_r=reserve(mirror_db,commerce,released_at,subject='next',policy='shared_5',key='released-seat-request')
    assert next_r['account_id']=='three'
    with pytest.raises(Denied):
        mirror_db.write_now(lambda c:access.ticket_on(c,'business',g['grant_id'],released_at))


def test_late_paid_reservation_cannot_take_new_users_shared_seats(commerce,mirror_db,now,refresh_slot_observation):
    from mirror_control.errors import SoldOut
    configure(mirror_db,commerce,now)
    mirror_db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id<>'three'"))
    old=reserve(mirror_db,commerce,now,policy='shared_3')
    refresh_slot_observation(mirror_db,now+901)
    for i in range(3):reserve(mirror_db,commerce,now+901,subject=f'new-user-{i}',policy='shared_3',key=f'new-shared-request-{i}')
    with pytest.raises(SoldOut):
        activate(mirror_db,commerce,old,now+902)
    assert mirror_db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==0


def test_renewal_is_once_only_and_preserves_remaining_time(commerce,mirror_db,now):
    configure(mirror_db,commerce,now)
    g=activate(mirror_db,commerce,reserve(mirror_db,commerce,now),now+1)
    def renew(at):
        return mirror_db.write_now(lambda c:commerce.renew_on(c,client_id='business',grant_id=g['grant_id'],duration_seconds=2592000,expected_expires_at=g['expires_at'],request_key='renew-request-key-0001',at=at))
    a=renew(now+200)
    b=renew(now+300)
    assert a['expires_at']==b['expires_at']==g['expires_at']+2592000
    assert a['retain_until']==a['expires_at']+259200
    assert a['account_id']==g['account_id']


def test_business_client_cannot_activate_another_clients_reservation(commerce,mirror_db,now):
    from mirror_control.errors import Denied
    configure(mirror_db,commerce,now)
    r=reserve(mirror_db,commerce,now)
    with pytest.raises(Denied):
        mirror_db.write_now(lambda c:commerce.activate_on(c,client_id='another-client',reservation_id=r['reservation_id'],request_key='stolen-request-key',at=now))


def test_stale_inventory_still_rejects_reservation_until_fresh_observation(commerce,mirror_db,now,refresh_slot_observation):
    from mirror_control.errors import SoldOut
    configure(mirror_db,commerce,now)
    with pytest.raises(SoldOut):
        reserve(mirror_db,commerce,now+901,policy='shared_5',key='stale-observation-request')
    refresh_slot_observation(mirror_db,now+901)
    fresh=reserve(mirror_db,commerce,now+901,policy='shared_5',key='fresh-observation-request')
    assert fresh['account_id']=='five'


def test_exclusive_cleanup_cannot_release_active_or_retained_tenant(commerce,mirror_db,now,refresh_slot_observation):
    configure(mirror_db,commerce,now)
    # Construct a persisted legacy exclusive entitlement without selling a retired product.
    mirror_db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id<>'three'"))
    g=activate(mirror_db,commerce,reserve(mirror_db,commerce,now,policy='shared_3',duration=604800),now+1)
    def legacy(c):
        c.execute("UPDATE commerce_grants SET pool_policy='exclusive' WHERE grant_id=?",(g['grant_id'],))
        c.execute("UPDATE commerce_policies SET pool_policy='exclusive' WHERE account_id='three'")
        c.execute("INSERT INTO commerce_exclusive_owners VALUES ('three','business','alice',?)",(now,))
    mirror_db.write_now(legacy)
    for at in (now+2,g['expires_at']+1):
        refresh_slot_observation(mirror_db,at)
        with pytest.raises(ValueError,match='account_occupied'):
            mirror_db.write_now(lambda c:commerce.confirm_hygiene_on(
                c,'three','synthetic-operator','Synthetic fixture cannot evict a protected tenant',at))
    owner=mirror_db.read_now(lambda c:c.execute('SELECT subject_ref FROM commerce_exclusive_owners WHERE account_id=?',('three',)).fetchone()[0])
    assert owner=='alice'


def test_retired_exclusive_cannot_be_newly_sold(commerce,mirror_db,now):
    configure(mirror_db,commerce,now)
    with pytest.raises(ValueError,match='product_retired'):
        reserve(mirror_db,commerce,now,policy='exclusive')
    assert mirror_db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM commerce_reservations').fetchone()[0])==0


def test_campaign_bonus_uses_existing_compensation_once(commerce,mirror_db,now):
    """Both gifted durations are delivered by normal reservation + audited compensation."""
    configure(mirror_db,commerce,now)
    for index,(base,bonus,retention) in enumerate(((86400,86400,0),(604800,172800,86400))):
        r=reserve(mirror_db,commerce,now,subject='campaign-'+str(index),key='campaign-reserve-'+str(index),duration=base)
        g=activate(mirror_db,commerce,r,now,key='campaign-activate-'+str(index))
        def extend(c):return commerce.compensate_on(c,client_id='business',grant_id=g['grant_id'],seconds=bonus,expected_expires_at=g['expires_at'],request_key='first-bonus:'+str(index),operator='campaign',reason='first purchase bonus',at=now)
        first=mirror_db.write_now(extend);replay=mirror_db.write_now(extend)
        assert first==replay
        assert first['expires_at']==now+base+bonus
        assert first['retain_until']==first['expires_at']+retention
