"""Approved shared inventory promises; committed RED before implementation."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from mirror_control import access, clock, commerce, public_benefit
from mirror_control.errors import SoldOut

from tests.conftest import add_account


def enroll(db, at, aid='acc-1', tier='plus'):
    add_account(db, aid, tier=tier)
    db.write_now(lambda c: commerce.enroll_on(c, aid, at))


def hold(db, at, subject, policy='shared_5', key=None):
    return db.write_now(lambda c: commerce.reserve_on(c, client_id='c', subject_ref=subject,
        tier='plus', pool_policy=policy, duration_seconds=86400,
        request_key=key or 'reserve-'+subject, at=at))


def activate(db, at, r, key=None):
    return db.write_now(lambda c: commerce.activate_on(c, client_id='c', reservation_id=r['reservation_id'],
        request_key=key or 'activate-'+r['reservation_id'], at=at))


def fresh(db, at):
    db.write_now(lambda c:c.execute('UPDATE slot_snapshots SET last_synced_at=?',(at,)))


def policy(db, aid='acc-1'):
    return db.read_now(lambda c:c.execute('SELECT pool_policy FROM commerce_policies WHERE account_id=?',(aid,)).fetchone())


def test_subject_ban_is_scoped_and_releases_shared_seat(db,at):
    import sqlite3

    from mirror_control.errors import Denied
    with clock.frozen(at):
        enroll(db,at)
        banned=activate(db,at,hold(db,at,'target'))
        other=activate(db,at,hold(db,at,'other'))
        db.write_now(lambda c:public_benefit.start_task_on(c,banned['grant_id'],'banned-running','chat',at))
        pending=db.write_now(lambda c:commerce.reserve_renewal_on(c,client_id='c',grant_id=banned['grant_id'],
            duration_seconds=86400,expected_expires_at=banned['expires_at'],request_key='renewal-before-ban',at=at))
        assert db.write_now(lambda c:commerce.ban_subject_on(c,'c','target','ban-test-key-1',at))=={'banned':True}
        assert db.write_now(lambda c:commerce.ban_subject_on(c,'c','target','ban-test-key-1',at))=={'banned':True}
        assert db.read_now(lambda c:commerce.occupied_on(c,'acc-1',at))==1
        with pytest.raises(Denied):
            db.write_now(lambda c:access.ticket_on(c,'c',banned['grant_id'],at))
        with pytest.raises(Denied):
            hold(db,at,'target',key='new-hold-for-banned')
        with pytest.raises(Denied):
            activate(db,at,pending)
        assert db.read_now(lambda c:c.execute("SELECT state FROM pb_tasks WHERE task_id='banned-running'").fetchone()[0])=='cancelled'
        assert db.read_now(lambda c:commerce.get_reservation_on(c,'c',pending['reservation_id'],at))['state']=='cancelled'
        assert db.write_now(lambda c:access.ticket_on(c,'c',other['grant_id'],at))
        assert db.write_now(lambda c:commerce.reserve_on(c,client_id='other-client',subject_ref='target',
            tier='plus',pool_policy='shared_5',duration_seconds=86400,request_key='tenant-independent',at=at))
        with sqlite3.connect(db.path.with_name('audit.sqlite3')) as audit:
            assert audit.execute("SELECT COUNT(*) FROM audit_log WHERE action='admin.action' AND object_id='target'").fetchone()[0]==1
            assert audit.execute("SELECT COUNT(*) FROM audit_log WHERE action='admin.action' AND object_id='banned-running'").fetchone()[0]==1


def test_empty_inventory_is_shared_scenario_capacity_and_not_legacy(db, at):
    with clock.frozen(at):
        enroll(db,at)
        assert policy(db) is None
        for p,limit in [('shared_3',3),('shared_5',5)]:
            view=db.read_now(lambda c:commerce.capacity_on(c,'c','plus',p,at))
            assert view['available_seats']==limit
            assert view['unassigned_accounts']==1
            assert view['capacity_kind']=='scenario'
        with pytest.raises(SoldOut):
            db.write_now(lambda c:access.create_on(c,'other','user','plus',at+100,'legacy-dynamic-test',at))


def test_first_hold_locks_type_and_fill_first_preserves_empty_account(db,at):
    with clock.frozen(at):
        for aid in ['a','b','c']:enroll(db,at,aid)
        first=hold(db,at,'one','shared_3')
        assert first['account_id']=='a'
        for i in range(2):assert hold(db,at,'next'+str(i),'shared_3')['account_id']=='a'
        assert hold(db,at,'fourth','shared_3')['account_id']=='b'
        assert hold(db,at,'five','shared_5')['account_id']=='c'
        assert policy(db,'a')[0]=='shared_3'
        assert policy(db,'c')[0]=='shared_5'


def test_selection_explains_full_vehicle_and_winner_without_subject(db, at):
    with clock.frozen(at):
        enroll(db, at, 'a')
        enroll(db, at, 'b')
        for i in range(3):
            hold(db, at, 'hold-' + str(i), 'shared_3')
        r = hold(db, at, 'private-subject', 'shared_3')
        assert r['account_id'] == 'b'
        activate(db, at, r)
        rows = db.read_now(lambda c: c.execute(
            "SELECT action,detail FROM audit_events WHERE target=? AND action LIKE 'commerce.selection.%'",
            (r['reservation_id'],)).fetchall())
        details = {(row['action'], item['account']): item for row in rows if (item := json.loads(row['detail']))}
        for stage in ('reserve', 'activate'):
            assert details['commerce.selection.'+stage, 'a']['reason'] == 'full'
            assert details['commerce.selection.'+stage, 'a']['reserved'] == 3
            assert details['commerce.selection.'+stage, 'b']['reason'] == 'selected'
            assert details['commerce.selection.'+stage, 'b']['reserved'] == 0
        assert all('private-subject' not in row['detail'] for row in rows)


def test_fill_first_ignores_nonblocking_processing_load(db,at):
    with clock.frozen(at):
        enroll(db,at,'a');enroll(db,at,'b')
        g=activate(db,at,hold(db,at,'first'))
        for i in range(8):db.write_now(lambda c,i=i:public_benefit.start_task_on(c,g['grant_id'],'task'+str(i),'chat',at))
        assert hold(db,at,'second')['account_id']=='a'


@pytest.mark.anyio
async def test_sold_out_records_reason_under_request_without_committing_hold(db, at):
    from httpx import ASGITransport, AsyncClient
    from mirror_control.web import build
    secret = 'synthetic-commerce-integration-key-for-tests'
    with clock.frozen(at):
        enroll(db, at, 'a')
        for i in range(3):
            hold(db, at, 'hold-' + str(i), 'shared_3')
        app = build(db, origin='https://control.test', mirror_origin='https://mirror.test',
                    entry_key='synthetic', clients={'c': {'secret':secret, 'tiers':['plus'], 'max_ttl':86400}})
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://control.test') as client:
            response = await client.post('/v1/reservations',
                headers={'x-mirror-client':'c', 'authorization':'Bearer '+secret},
                json={'tier':'plus','pool_policy':'shared_3','duration_seconds':86400,
                      'subject_ref':'failed-private-subject','request_key':'reserve-failed-request'})
        assert response.status_code == 409
        rid = response.headers['x-request-id']
        assert response.json()['request_id'] == rid
        rows = db.read_now(lambda c: c.execute(
            "SELECT detail FROM audit_events WHERE action='commerce.selection.reserve_refused' AND target=?",
            (rid,)).fetchall())
        assert len(rows) == 1 and json.loads(rows[0]['detail'])['reason'] == 'full'
        assert 'failed-private-subject' not in rows[0]['detail']
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM commerce_reservations').fetchone()[0]) == 3


def test_cancel_and_timeout_release_type_but_do_not_change_history(db,at):
    with clock.frozen(at):
        enroll(db,at)
        r=hold(db,at,'one','shared_3')
        db.write_now(lambda c:commerce.cancel_on(c,'c',r['reservation_id'],at))
        assert policy(db) is None
        next_hold=hold(db,at,'two','shared_5')
        later=at+901;fresh(db,later)
        last=hold(db,later,'three','shared_3')
        assert last['assignment_generation']>next_hold['assignment_generation']
        assert policy(db)[0]=='shared_3'
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM commerce_reservations').fetchone()[0])==3


def test_late_payment_uses_same_product_replacement_and_is_idempotent(db,at):
    with clock.frozen(at):
        enroll(db,at,'a');enroll(db,at,'b')
        late=hold(db,at,'late','shared_3')
        after=at+901;fresh(db,after)
        assert hold(db,after,'other','shared_5')['account_id']=='a'
        g=activate(db,after,late)
        assert g['account_id']=='b' and g['pool_policy']=='shared_3'
        assert activate(db,after,late)['grant_id']==g['grant_id']
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM commerce_grants').fetchone()[0])==1


def test_late_payment_can_reclaim_original_empty_account(db,at):
    with clock.frozen(at):
        enroll(db,at)
        late=hold(db,at,'late','shared_3')
        after=at+901;fresh(db,after)
        assert activate(db,after,late)['account_id']=='acc-1'
        assert policy(db)[0]=='shared_3'


def test_unhealthy_original_late_payment_moves_without_downgrade(db,at):
    with clock.frozen(at):
        enroll(db,at,'a');enroll(db,at,'b')
        late=hold(db,at,'late','shared_3')
        db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id='a'"))
        assert activate(db,at+1,late)['account_id']=='b'


def test_no_inventory_late_payment_rolls_back_without_grant(db,at):
    with clock.frozen(at):
        enroll(db,at)
        late=hold(db,at,'late','shared_3')
        after=at+901;fresh(db,after);hold(db,after,'other','shared_5')
        with pytest.raises(SoldOut):activate(db,after,late)
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM commerce_grants').fetchone()[0])==0
        assert policy(db)[0]=='shared_5'


def test_retained_seat_and_running_task_block_retype(db,at):
    with clock.frozen(at):
        enroll(db,at)
        r=db.write_now(lambda c:commerce.reserve_on(c,client_id='c',subject_ref='week',tier='plus',pool_policy='shared_3',duration_seconds=604800,request_key='week',at=at))
        g=activate(db,at,r)
        db.write_now(lambda c:public_benefit.start_task_on(c,g['grant_id'],'long','research',at))
        after=g['expires_at']+1;fresh(db,after)
        with pytest.raises(SoldOut):hold(db,after,'next','shared_5')
        after=g['retain_until']+1;fresh(db,after)
        with pytest.raises(SoldOut):hold(db,after,'next','shared_5')
        db.write_now(lambda c:public_benefit.finish_task_on(c,g['grant_id'],'long','completed',after))
        assert hold(db,after,'next','shared_5')['account_id']=='acc-1'
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_owners').fetchone()[0])==1


def test_unresolved_recovery_blocks_retyping_even_terminal_task(db,at):
    with clock.frozen(at):
        enroll(db,at)
        g=activate(db,at,hold(db,at,'old','shared_3'))
        db.write_now(lambda c:public_benefit.start_task_on(c,g['grant_id'],'uncertain','chat',at))
        db.write_now(lambda c:public_benefit.finish_task_on(c,g['grant_id'],'uncertain','completed',at))
        db.write_now(lambda c:c.execute("INSERT INTO pb_task_recovery(task_id,lost_at,deadline_at,last_checked_at) VALUES ('uncertain',?,?,?)",(at,at+100000,at)))
        after=g['expires_at']+1;fresh(db,after)
        with pytest.raises(SoldOut):hold(db,after,'new','shared_5')


def test_parallel_first_orders_cannot_mix_types_or_oversell(db,at):
    with clock.frozen(at):
        enroll(db,at);barrier=Barrier(12)
        def attempt(i):
            barrier.wait(timeout=10)
            try:return hold(db,at,'parallel'+str(i),'shared_3' if i%2 else 'shared_5')
            except SoldOut:return None
            finally:db.close()
        with ThreadPoolExecutor(max_workers=12) as pool:results=list(pool.map(attempt,range(12)))
        good=[r for r in results if r]
        assert len({r['pool_policy'] for r in good})==1
        assert len(good)==commerce.LIMITS[good[0]['pool_policy']]


def test_repeated_reserve_keeps_original_expiry_and_one_seat(db,at):
    with clock.frozen(at):
        enroll(db,at)
        a=hold(db,at,'one');b=hold(db,at+100,'one',key='another-key')
        assert a['reservation_id']==b['reservation_id'] and b['reserved_until']==at+900
        assert db.read_now(lambda c:commerce.occupied_on(c,'acc-1',at))==1


def test_exclusive_new_reservation_rejected_even_with_legacy_policy(db,at):
    with clock.frozen(at):
        add_account(db)
        db.write_now(lambda c:commerce.set_policy_on(c,'acc-1','exclusive',at))
        with pytest.raises(ValueError,match='product_retired'):hold(db,at,'new','exclusive')


def test_observation_stale_late_payment_remains_pending_not_soldout(db,at):
    with clock.frozen(at):
        enroll(db,at)
        r=hold(db,at,'late','shared_3')
        with pytest.raises(commerce.ActivationPending):activate(db,at+901,r)
        fresh(db,at+917)
        assert activate(db,at+917,r)['pool_policy']=='shared_3'


def test_dynamic_reuse_preserves_owner_isolation(db,at):
    with clock.frozen(at):
        enroll(db,at)
        g=activate(db,at,hold(db,at,'old','shared_3'))
        before=db.read_now(lambda c:c.execute('SELECT owner_id FROM pb_leases WHERE lease_id=?',(g['grant_id'],)).fetchone()[0])
        after=g['expires_at']+1;fresh(db,after)
        new=activate(db,after,hold(db,after,'new','shared_5'))
        owners=db.read_now(lambda c:c.execute('SELECT owner_id FROM pb_leases ORDER BY created_at').fetchall())
        assert len(owners)==2 and owners[0][0]==before and owners[1][0]!=before
        assert new['account_id']==g['account_id']


def test_migration_preserves_live_types_releases_empty_and_rolls_back_new_state(db,at):
    from mirror_control import inventory_migration as migration
    with clock.frozen(at):
        for aid in ['a','b','c']:
            add_account(db,aid)
            db.write_now(lambda c,aid=aid:commerce.set_policy_on(c,aid,'shared_5',at))
        live=activate(db,at,hold(db,at,'old'))
        plan=db.read_now(lambda c:migration.plan_on(c,at))
        assert plan['counts']=={'unassign':2,'preserve':1,'quarantine_exclusive':0,'blocked':0}
        first=db.write_now(lambda c:migration.apply_on(c,'m1','test',at))
        assert db.write_now(lambda c:migration.apply_on(c,'m1','test',at))==first
        assert policy(db,'b') is None and policy(db,'a')[0]=='shared_5'
        new=activate(db,at,hold(db,at,'new','shared_3'))
        db.write_now(lambda c:migration.rollback_on(c,'m1','test',at))
        assert policy(db,new['account_id'])[0]=='shared_3'
        assert policy(db,'c')[0]=='shared_5'
        assert db.read_now(lambda c:commerce.grant_on(c,'c',live['grant_id']))['expires_at']==live['expires_at']
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM commerce_grants').fetchone()[0])==2


def test_migration_quarantines_historic_exclusive_and_blocks_mixed_inventory(db,at):
    from mirror_control import inventory_migration as migration
    with clock.frozen(at):
        enroll(db,at)
        g=activate(db,at,hold(db,at,'old'))
        db.write_now(lambda c:c.execute("UPDATE commerce_policies SET pool_policy='shared_3'"))
        assert db.read_now(lambda c:migration.plan_on(c,at))['counts']['blocked']==1
        with pytest.raises(ValueError,match='inventory_audit_blocked'):
            db.write_now(lambda c:migration.apply_on(c,'bad','test',at))
        db.write_now(lambda c:c.execute("UPDATE commerce_policies SET pool_policy='exclusive'"))
        after=g['retain_until']+1
        assert db.read_now(lambda c:migration.plan_on(c,after))['counts']['quarantine_exclusive']==1
        db.write_now(lambda c:migration.apply_on(c,'quarantine','test',after))
        assert policy(db)[0]=='exclusive'


def test_new_seat_never_invalidates_existing_shared_binding(db,at):
    from mirror_control import accounts
    with clock.frozen(at):
        enroll(db,at)
        g=activate(db,at,hold(db,at,'one'))
        before=db.read_now(lambda c:accounts.credentials_for_on(c,'acc-1'))['binding_version']
        ticket=db.write_now(lambda c:access.ticket_on(c,'c',g['grant_id'],at))
        who=db.write_now(lambda c:public_benefit.consume_on(c,ticket,at))
        activate(db,at,hold(db,at,'two'))
        after=db.read_now(lambda c:accounts.credentials_for_on(c,'acc-1'))['binding_version']
        assert before==after
        assert who.account_id=='acc-1'
        assert db.read_now(lambda c:commerce.grant_on(c,'c',g['grant_id']))['released_at'] is None


def test_last_seat_and_duplicate_activation_are_atomic(db,at):
    with clock.frozen(at):
        enroll(db,at)
        for i in range(2):activate(db,at,hold(db,at,'prefill'+str(i),'shared_3'))
        barrier=Barrier(8)
        def attempt(i):
            barrier.wait(timeout=10)
            try:return hold(db,at,'last'+str(i),'shared_3')
            except SoldOut:return None
            finally:db.close()
        with ThreadPoolExecutor(max_workers=8) as pool:results=list(pool.map(attempt,range(8)))
        good=[r for r in results if r];assert len(good)==1
        barrier=Barrier(8)
        def complete(i):
            barrier.wait(timeout=10)
            try:return activate(db,at,good[0],key='distinct-activate-'+str(i))['grant_id']
            finally:db.close()
        with ThreadPoolExecutor(max_workers=8) as pool:grants=list(pool.map(complete,range(8)))
        assert len(set(grants))==1
        assert db.read_now(lambda c:commerce.occupied_on(c,'acc-1',at))==3


def test_readonly_renewal_lookup_scoped_and_no_double_extension(db,at):
    from fastapi.testclient import TestClient
    from mirror_control.web import build
    config={key:{'secret':'synthetic-secret-' + key + '-12345678901234567890','tiers':['plus'],'max_ttl':2592000} for key in ('c','other')}
    with clock.frozen(at):
        enroll(db,at)
        g=activate(db,at,hold(db,at,'one'))
        result=db.write_now(lambda c:commerce.renew_on(c,client_id='c',grant_id=g['grant_id'],duration_seconds=86400,expected_expires_at=g['expires_at'],request_key='activate:old-order',at=at))
        app=build(db,origin='https://control.test',mirror_origin='https://mirror.test',entry_key='internal',clients=config)
        with TestClient(app,base_url='https://control.test') as client:
            headers={'x-mirror-client':'c','authorization':'Bearer '+config['c']['secret']}
            url='/v1/grants/'+g['grant_id']+'/renewals/'
            for _ in range(2):
                response=client.get(url+'activate:old-order',headers=headers)
                assert response.status_code==200 and response.json()['expires_at']==result['expires_at']
                assert 'account_id' not in response.json()
            assert client.get(url+'missing',headers=headers).status_code==404
            other={'x-mirror-client':'other','authorization':'Bearer '+config['other']['secret']}
            assert client.get(url+'activate:old-order',headers=other).status_code==403
        assert db.read_now(lambda c:commerce.grant_on(c,'c',g['grant_id']))['expires_at']==result['expires_at']


def test_health_tier_and_retired_renewal_boundaries(db,at):
    with clock.frozen(at):
        enroll(db,at,'plus');enroll(db,at,'pro','pro')
        db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id='plus'"))
        with pytest.raises(SoldOut):hold(db,at,'nobody')
        assert db.read_now(lambda c:commerce.capacity_on(c,'c','pro','shared_3',at))['available_seats']==3
        db.write_now(lambda c:c.execute("UPDATE accounts SET status='active' WHERE account_id='plus'"))
        g=activate(db,at,hold(db,at,'legacy'))
        db.write_now(lambda c:c.execute("UPDATE commerce_grants SET pool_policy='exclusive' WHERE grant_id=?",(g['grant_id'],)))
        with pytest.raises(ValueError,match='product_retired'):
            db.write_now(lambda c:commerce.renew_on(c,client_id='c',grant_id=g['grant_id'],duration_seconds=86400,expected_expires_at=g['expires_at'],request_key='exclusive-renew',at=at))
        assert db.write_now(lambda c:access.ticket_on(c,'c',g['grant_id'],at))
        assert db.read_now(lambda c:commerce.grant_on(c,'c',g['grant_id']))['expires_at']==g['expires_at']


def test_nine_account_six_paid_seat_migration_and_snapshot_compatibility(db,at):
    from mirror_control import inventory_migration as migration
    with clock.frozen(at):
        # Production-shaped input: original five vehicles occupied, four newly added.
        for i in range(9):
            add_account(db,'a'+str(i))
            db.write_now(lambda c,i=i:commerce.set_policy_on(c,'a'+str(i),'shared_5',at))
        for i in range(6):
            r=hold(db,at,'paid'+str(i))
            # Seed original distribution without moving any live production user.
            def old_assignment(c):
                aid='a'+str(i%5)
                commerce._set_type_on(c,aid,'shared_5',at)
                c.execute('UPDATE commerce_reservations SET account_id=? WHERE reservation_id=?',(aid,r['reservation_id']))
                c.execute('UPDATE commerce_reservation_assignments SET generation=(SELECT generation FROM commerce_inventory WHERE account_id=?) WHERE reservation_id=?',(aid,r['reservation_id']))
            db.write_now(old_assignment)
            activate(db,at,r)
        before=db.read_now(lambda c:[tuple(r) for r in c.execute('SELECT * FROM pb_leases ORDER BY lease_id')])
        db.write_now(lambda c:migration.apply_on(c,'nine','test',at))
        assert db.read_now(lambda c:commerce.occupied_on(c,'a0',at))==2
        assert db.read_now(lambda c:commerce.capacity_on(c,'c','plus','shared_5',at))['available_seats']==39
        assert db.read_now(lambda c:commerce.capacity_on(c,'c','plus','shared_3',at))['available_seats']==12
        db.write_now(lambda c:migration.rollback_on(c,'nine','test',at))
        after=db.read_now(lambda c:[tuple(r) for r in c.execute('SELECT * FROM pb_leases ORDER BY lease_id')])
        assert after==before
        # Old deployed code uses INSERT VALUES without a column list.
        assert len(db.read_now(lambda c:c.execute('PRAGMA table_info(commerce_reservations)').fetchall()))==11


def test_old_expired_shared_grant_cannot_renew_over_replacement(db,at):
    with clock.frozen(at):
        enroll(db,at,'a');enroll(db,at,'b')
        old=activate(db,at,hold(db,at,'same'))
        after=old['expires_at']+1;fresh(db,after)
        new=activate(db,after,hold(db,after,'same',key='second-purchase'))
        with pytest.raises(ValueError,match='active_grant_exists'):
            db.write_now(lambda c:commerce.renew_on(c,client_id='c',grant_id=old['grant_id'],duration_seconds=86400,expected_expires_at=old['expires_at'],request_key='old-renew',at=after))
        assert db.read_now(lambda c:commerce.grant_on(c,'c',new['grant_id']))['released_at'] is None


def test_cli_plan_does_not_install_schema_or_change_source(db,at):
    import hashlib
    import os
    import subprocess
    import sys
    from pathlib import Path
    with clock.frozen(at):
        add_account(db)
        # Model a source database that has not received additive migration 4.
        db.write_now(lambda c:c.execute('DROP TABLE commerce_reservation_assignments'))
        db.write_now(lambda c:c.execute('DROP TABLE commerce_inventory_migrations'))
        db.write_now(lambda c:c.execute('DROP TABLE commerce_inventory'))
        db.write_now(lambda c:c.execute('DELETE FROM schema_migrations WHERE version=4'))
        db.read_now(lambda c:c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall())
        db.close()
        before=hashlib.sha256(db.path.read_bytes()).hexdigest()
        control=Path(__file__).resolve().parents[1]
        env={**os.environ,'PYTHONPATH':str(control)}
        result=subprocess.run([sys.executable,'-m','mirror_control.inventory_migration','--database',str(db.path),'--action','plan'],env=env,text=True,capture_output=True)
        assert result.returncode==0,result.stderr
        assert hashlib.sha256(db.path.read_bytes()).hexdigest()==before
        assert not db.read_now(lambda c:c.execute("SELECT 1 FROM sqlite_master WHERE name='commerce_inventory'").fetchone())


def test_compensation_never_revives_untyped_or_duplicate_old_grant(db,at):
    with clock.frozen(at):
        enroll(db,at)
        old=activate(db,at,hold(db,at,'same'))
        after=old['expires_at']+1;fresh(db,after)
        db.write_now(lambda c:public_benefit.sweep_on(c,after))
        assert policy(db) is None
        def compensate():
            return db.write_now(lambda c:commerce.compensate_on(c,client_id='c',grant_id=old['grant_id'],seconds=60,expected_expires_at=old['expires_at'],request_key='compensate-old',operator='test',reason='confirmed outage',at=after))
        with pytest.raises(SoldOut):compensate()
        new=activate(db,after,hold(db,after,'same',key='second-paid-order'))
        with pytest.raises(ValueError,match='active_grant_exists'):compensate()
        assert db.read_now(lambda c:commerce.grant_on(c,'c',new['grant_id']))['released_at'] is None
