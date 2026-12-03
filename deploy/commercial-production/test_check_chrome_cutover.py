import json
import sqlite3

from check_chrome_cutover import check, check_worker_config

AT = 1000


def fixture():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE public_slots(slot_id,source,state,proxy_trusted);
    CREATE TABLE slot_snapshots(slot_id,schedulable,chrome_ready,last_synced_at,last_error);
    CREATE TABLE accounts(account_id,slot_id,status,purpose,client_profile_source);
    CREATE TABLE pb_leases(lease_id,account_id,released_at,expires_at,release_reason,external);
    CREATE TABLE pb_quota_leases(lease_id,deadline,reserved_until);
    CREATE TABLE pb_tasks(lease_id,state);
    CREATE TABLE commerce_grants(grant_id,retain_until);
    CREATE TABLE pool_leases(account_id,site,released_at,expires_at);
    CREATE TABLE commerce_reservations(account_id,state,reserved_until);
    CREATE TABLE public_slot_operations(slot_id,state);
    INSERT INTO public_slots VALUES ('managed-a','managed','ready',0);
    INSERT INTO slot_snapshots VALUES ('managed-a',1,1,999,'');
    INSERT INTO accounts VALUES ('a','managed-a','active','paid','linux-chrome');
    """)
    return db


def test_fails_closed_for_unallowlisted_legacy_slot_and_live_hold():
    with fixture() as db:
        assert check(db, 'commercial', {'managed-a'}, AT)['ready']
        db.executescript("""
        INSERT INTO public_slots VALUES ('legacy','managed','ready',1);
        INSERT INTO accounts VALUES ('b','legacy','off','off','linux-chrome');
        INSERT INTO pb_leases VALUES ('g','b',900,900,'expired',0);
        INSERT INTO commerce_grants VALUES ('g',2000);
        """)
        result = check(db, 'commercial', {'managed-a'}, AT)
        assert not result['ready']
        assert result['slots'][0] == {
            'slot': 'legacy', 'account_count': 1, 'effective_holds_or_tasks': 1,
            'blockers': ['missing_from_allowlist', 'legacy_proxy'],
        }
        assert db.execute("SELECT retain_until FROM commerce_grants").fetchone()[0] == 2000


def test_public_parked_external_copy_is_not_a_local_slot_but_live_borrow_blocks():
    with fixture() as db:
        db.executescript("""
        INSERT INTO accounts VALUES ('external','commercial-slot','paused','off','linux-chrome');
        INSERT INTO pb_leases VALUES ('e','external',NULL,2000,'',1);
        INSERT INTO pb_quota_leases VALUES ('e',999,999);
        INSERT INTO pb_tasks VALUES ('e','running');
        """)
        result = check(db, 'public', {'managed-a'}, AT)
        assert not result['ready'] and result['external_leases_needing_reconciliation'] == 1
        assert [r['slot'] for r in result['slots']] == ['managed-a']
        db.execute("UPDATE pb_tasks SET state='completed'")
        db.commit()
        assert check(db, 'public', {'managed-a'}, AT)['ready']


def test_freshness_and_pending_job_are_independent_blockers():
    with fixture() as db:
        db.executescript("""
        UPDATE slot_snapshots SET last_synced_at=100;
        INSERT INTO public_slot_operations VALUES ('managed-a','queued');
        """)
        report = check(db, 'commercial', {'managed-a'}, AT)
        assert report['slots'][0]['blockers'] == ['observation_stale', 'slot_operation_pending']


def test_candidate_worker_config_checks_shape_and_secret_stays_hidden(tmp_path):
    db = tmp_path/'db'
    candidate = tmp_path/'worker.json'
    config = {'db':str(db), 'managed_only':True, 'slot_routes':{'managed-a':{}},
              'chrome_pool':{'panel_token':'leave-this-private'}}
    candidate.write_text(json.dumps(config))
    candidate.chmod(0o600)
    assert check_worker_config(candidate, db, {'managed-a'}) == []
    config['managed_only'] = 'true'
    config['slot_routes']['managed-a']['relay_socks'] = 'legacy-relay-secret'
    candidate.write_text(json.dumps(config))
    assert check_worker_config(candidate, db, {'other'}) == [
        'managed_only_not_enabled', 'worker_allowlist_mismatch', 'worker_legacy_relay',
    ]
