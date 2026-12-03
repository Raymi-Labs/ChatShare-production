"""Deletion removes private data while preserving financial records and timed seats."""
import json

import pytest

from utils import store

NOW = 2_000_000_000
DAY = 86400
EMAIL = 'purge@example.test'
SEED = 'private-original-seed'



@pytest.fixture(autouse=True)
def isolated_usage_deletion_state(monkeypatch):
    from utils import usage, globals as app_globals
    monkeypatch.setattr(usage, '_deleted_seeds', set())
    monkeypatch.setattr(app_globals, '_deleted_user_seeds', set(), raising=False)


def seed_pending(*, density='solo', expires=None):
    expires = NOW + 10 * DAY if expires is None else expires
    store.upsert_user_auth(EMAIL, password_hash='synthetic', seed=SEED, status='pending_deletion',
                           deletion_due_at=NOW, deletion_requested_at=NOW - DAY)
    store.upsert_user(SEED, plan_type='plus', current_account='synthetic-account', status='active')
    store.create_order('keep-financial-record', EMAIL, f'plus-{density}-1m', '99', status='paid')
    with store._connect() as conn:
        conn.execute('UPDATE user_auth SET deletion_due_at=?,deletion_requested_at=? WHERE email=?', (NOW,NOW-DAY,EMAIL))
        conn.execute('UPDATE orders SET created_at=?,expires_at=? WHERE order_id=?',
                     (expires - 30 * DAY, expires, 'keep-financial-record'))
        conn.execute("INSERT INTO conversations(conv_id,seed,title) VALUES('private-conversation',?,'private title')", (SEED,))
        conn.execute("INSERT INTO usage_events(seed,kind) VALUES(?,'private usage')", (SEED,))
        conn.execute("INSERT INTO trial_grants(email,seed,tier,total,used) VALUES(?,?,'plus',3,1)", (EMAIL, SEED))
        conn.execute("INSERT INTO trial_reservations(res_id,email,seed,status) VALUES('private-trial',?,?,'settled')", (EMAIL, SEED))
        conn.execute("INSERT INTO email_tokens(token,email,kind) VALUES('private-reset',?,'reset')", (EMAIL,))
        conn.execute("INSERT INTO user_sessions(sid,email) VALUES('private-device',?)", (EMAIL,))
        conn.executescript(store._NOTIF_SCHEMA_SQL)
        conn.execute("INSERT INTO notifications(email,category,kind,occurred_at) VALUES(?,'system','private',?)", (EMAIL,NOW))
        conn.execute("INSERT INTO notification_preferences(email,category) VALUES(?,'system')", (EMAIL,))
        conn.execute('INSERT INTO notification_state(email) VALUES(?)', (EMAIL,))
    return expires


def test_purge_removes_private_rows_keeps_financial_record_and_anonymous_lease(db):
    expires = seed_pending()
    assert store.purge_due_deletions(now=NOW) == 1
    assert store.get_user_auth(EMAIL) is None
    assert store.get_user(SEED) is None
    assert store.get_order('keep-financial-record') is not None
    with store._connect() as conn:
        for table in ('conversations','usage_events','trial_grants','trial_reservations'):
            assert conn.execute(f'SELECT count(*) FROM {table} WHERE seed=?', (SEED,)).fetchone()[0] == 0
        for table in ('user_sessions','email_tokens','notifications','notification_preferences','notification_state'):
            assert conn.execute(f'SELECT count(*) FROM {table} WHERE email=?', (EMAIL,)).fetchone()[0] == 0
    mapping = json.loads(store.get_meta('deleted.seat_leases.v1'))
    assert len(mapping) == 1
    assert EMAIL not in json.dumps(mapping) and SEED not in json.dumps(mapping)
    tombstone, lease = next(iter(mapping.items()))
    assert lease == {'until': expires + 3 * DAY, 'density': 'solo'}
    occupant = store.get_user(tombstone)
    assert occupant['current_account'] == 'synthetic-account'
    assert occupant['status'] == 'holding'
    with store._connect() as conn:
        assert store.deleted_seat_lease(conn, tombstone, NOW) == lease
        assert store.deleted_seat_lease(conn, tombstone, lease['until']) == {'expired': True}
        assert store.deleted_seat_lease(conn, 'unrelated', NOW) is None
    assert store.purge_due_deletions(now=lease['until'] - 1) == 0
    assert store.get_user(tombstone) is not None
    assert store.purge_due_deletions(now=lease['until']) == 0
    assert store.get_user(tombstone) is None
    assert json.loads(store.get_meta('deleted.seat_leases.v1')) == {}


def test_purge_does_not_keep_already_released_seats(db):
    seed_pending(expires=NOW - 10 * DAY)
    assert store.purge_due_deletions(now=NOW) == 1
    assert store.list_users() == []


def test_cancel_between_scan_and_transaction_preserves_all_user_data(db, monkeypatch):
    seed_pending()
    real_scan = store.list_pending_deletions
    def scan(*args, **kwargs):
        due = real_scan(*args, **kwargs)
        assert store.cancel_account_deletion(EMAIL)
        return due
    monkeypatch.setattr(store, 'list_pending_deletions', scan)
    assert store.purge_due_deletions(now=NOW) == 0
    assert store.get_user_auth(EMAIL)['status'] == 'active'
    assert store.get_user(SEED) is not None
    assert store.get_user_session('private-device') is not None
    with store._connect() as conn:
        assert conn.execute('SELECT count(*) FROM conversations WHERE seed=?',(SEED,)).fetchone()[0] == 1


def test_failed_purge_rolls_back_private_data_and_does_not_clear_cache(db, monkeypatch):
    from gateway import user
    seed_pending()
    monkeypatch.setattr(user.globals, 'seed_map', {SEED: {'token': 'synthetic-account', 'conversations': ['private-conversation']}})
    monkeypatch.setattr(user.globals, 'conversation_map', {'private-conversation': {'title': 'private'}})
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER fail_purge BEFORE DELETE ON user_auth BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    with pytest.raises(store.StoreError):
        user.purge_deleted_accounts(now=NOW)
    assert SEED in user.globals.seed_map
    assert 'private-conversation' in user.globals.conversation_map
    assert store.get_user(SEED) is not None
    assert store.get_user_auth(EMAIL) is not None


def test_successful_wrapper_clears_only_deleted_users_caches(db, monkeypatch):
    from gateway import user
    seed_pending()
    monkeypatch.setattr(user.globals, 'seed_map', {SEED: {'conversations':['private-conversation','cached-only']}, 'other': {'conversations':['other-conversation']}})
    monkeypatch.setattr(user.globals, 'conversation_map', {'private-conversation':{}, 'cached-only':{}, 'other-conversation':{}})
    assert user.purge_deleted_accounts(now=NOW) == 1
    assert user.globals.seed_map == {'other': {'conversations':['other-conversation']}}
    assert user.globals.conversation_map == {'other-conversation': {}}


def test_holding_seat_uses_remaining_original_retention(db):
    expires = seed_pending(density='shared', expires=NOW - 2 * DAY)
    assert store.purge_due_deletions(now=NOW) == 1
    mapping = json.loads(store.get_meta('deleted.seat_leases.v1'))
    lease = next(iter(mapping.values()))
    assert lease == {'until': expires + 3 * DAY, 'density': 'shared'}


def test_stacked_renewal_uses_latest_period_not_total_subscription_length(db):
    first_expiry = seed_pending(expires=NOW + 10 * DAY)
    store.create_order('stacked-renewal', EMAIL, 'plus-solo-1m', '99', status='paid')
    with store._connect() as conn:
        conn.execute("UPDATE orders SET created_at=?,expires_at=? WHERE order_id='stacked-renewal'",
                     (NOW - 20 * DAY, first_expiry + 30 * DAY))
    assert store.purge_due_deletions(now=NOW) == 1
    mapping = json.loads(store.get_meta('deleted.seat_leases.v1'))
    assert next(iter(mapping.values()))['until'] == first_expiry + 33 * DAY


def test_periodic_cache_persistence_does_not_resurrect_purged_private_rows(db, monkeypatch):
    from gateway import user
    seed_pending()
    monkeypatch.setattr(user.globals, 'seed_map', {SEED: {'conversations':['private-conversation']}})
    monkeypatch.setattr(user.globals, 'conversation_map', {'private-conversation':{'title':'private'}})
    user.purge_deleted_accounts(now=NOW)
    user.globals.persist_seed_map()
    user.globals.persist_conversation_map()
    assert store.get_user(SEED) is None
    with store._connect() as conn:
        assert conn.execute('SELECT count(*) FROM conversations WHERE seed=?',(SEED,)).fetchone()[0] == 0
    assert len(store.list_users()) == 1  # anonymous lease survives cache reconciliation


def test_purge_clears_checkout_claims_and_expires_pending_orders_but_keeps_financial_rows(db):
    seed_pending()
    store.create_order('unpaid-checkout', EMAIL, 'plus-solo-1m', '99', status='pending')
    store.create_order('other-checkout', 'other@example.test', 'plus-solo-1m', '99', status='pending')
    for oid in ('keep-financial-record', 'unpaid-checkout', 'other-checkout'):
        store.set_meta('checkout.capacity.v1:' + oid, json.dumps({'seed': SEED, 'until': NOW + DAY}))
    assert store.purge_due_deletions(now=NOW) == 1
    assert store.get_meta('checkout.capacity.v1:keep-financial-record') is None
    assert store.get_meta('checkout.capacity.v1:unpaid-checkout') is None
    assert store.get_meta('checkout.capacity.v1:other-checkout') is not None
    assert store.get_order('keep-financial-record')['status'] == 'paid'
    assert store.get_order('unpaid-checkout')['status'] == 'expired'
    assert store.get_order('other-checkout')['status'] == 'pending'
    assert len(json.loads(store.get_meta('deleted.seat_leases.v1'))) == 1


def test_pending_usage_is_discarded_before_periodic_flush(db, monkeypatch):
    from gateway import user
    from utils import usage
    seed_pending()
    monkeypatch.setattr(user.globals, 'seed_map', {})
    monkeypatch.setattr(user.globals, 'conversation_map', {})
    monkeypatch.setattr(usage, '_pending', [])
    usage.record_usage(SEED, 'synthetic-account', 'conversation')
    usage.record_usage('other-seed', 'other-account', 'conversation')
    assert usage.pending_count() == 2
    assert user.purge_deleted_accounts(now=NOW) == 1
    assert usage.pending_count() == 1
    assert usage.flush_usage() == 1
    with store._connect() as conn:
        assert conn.execute('SELECT count(*) FROM usage_events WHERE seed=?', (SEED,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM usage_events WHERE seed='other-seed'").fetchone()[0] == 1


def test_inflight_usage_after_purge_is_not_recorded(db, monkeypatch):
    from gateway import user
    from utils import usage
    seed_pending()
    monkeypatch.setattr(usage, '_pending', [])
    user.purge_deleted_accounts(now=NOW)
    usage.record_usage(SEED, 'synthetic-account', 'late-conversation')
    assert usage.pending_count() == 0
    assert usage.flush_usage() == 0


def test_flush_batch_and_purge_are_serialized_without_resurrecting_usage(db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from gateway import user
    from utils import usage
    seed_pending()
    monkeypatch.setattr(usage, '_pending', [])
    usage.record_usage(SEED, 'synthetic-account', 'conversation')
    batch_taken = threading.Event()
    allow_write = threading.Event()
    purge_started = threading.Event()
    real_write = store.add_usage_events

    def delayed_write(events):
        batch_taken.set()
        assert allow_write.wait(5)
        real_write(events)

    def purge():
        purge_started.set()
        return user.purge_deleted_accounts(now=NOW)

    monkeypatch.setattr(store, 'add_usage_events', delayed_write)
    with ThreadPoolExecutor(max_workers=2) as executor:
        flushing = executor.submit(usage.flush_usage)
        assert batch_taken.wait(5)
        purging = executor.submit(purge)
        assert purge_started.wait(5)
        # Give the purge a chance to race the detached batch. Correct code waits
        # on the usage lock until that batch is durable, then erases it.
        try:
            from concurrent.futures import TimeoutError
            with pytest.raises(TimeoutError):
                purging.result(timeout=0.1)
        finally:
            allow_write.set()
        assert flushing.result(timeout=5) == 1
        assert purging.result(timeout=5) == 1
    with store._connect() as conn:
        assert conn.execute('SELECT count(*) FROM usage_events WHERE seed=?', (SEED,)).fetchone()[0] == 0


def test_parallel_paid_tiers_keep_their_own_account_density_and_deadline(db):
    plus_expiry = seed_pending(density='shared', expires=NOW + 10 * DAY)
    store.upsert_account('synthetic-account', plan_type='plus', status='healthy')
    store.upsert_account('pro-reserved-account', plan_type='pro', status='healthy')
    store.create_order('parallel-pro', EMAIL, 'pro-solo-1m', '199', status='paid')
    pro_expiry = NOW + 20 * DAY
    with store._connect() as conn:
        conn.execute("UPDATE orders SET created_at=?,expires_at=? WHERE order_id='parallel-pro'",
                     (pro_expiry - 30 * DAY, pro_expiry))
    store.set_meta('checkout.capacity.v1:keep-financial-record', json.dumps({'account':'synthetic-account','density':'shared'}))
    store.set_meta('checkout.capacity.v1:parallel-pro', json.dumps({'account':'pro-reserved-account','density':'solo'}))
    assert store.purge_due_deletions(now=NOW) == 1
    leases = json.loads(store.get_meta('deleted.seat_leases.v1'))
    occupants = {row['current_account']: (row, leases[row['seed']]) for row in store.list_users()}
    assert len(occupants) == 2
    assert occupants['synthetic-account'][0]['plan_type'] == 'plus'
    assert occupants['synthetic-account'][1] == {'until':plus_expiry + 3 * DAY,'density':'shared'}
    assert occupants['pro-reserved-account'][0]['plan_type'] == 'pro'
    assert occupants['pro-reserved-account'][1] == {'until':pro_expiry + 3 * DAY,'density':'solo'}
    assert store.get_meta('checkout.capacity.v1:parallel-pro') is None
    store.purge_due_deletions(now=plus_expiry + 3 * DAY)
    assert [row['current_account'] for row in store.list_users()] == ['pro-reserved-account']
    store.purge_due_deletions(now=pro_expiry + 3 * DAY)
    assert store.list_users() == []


def test_paid_reservation_without_allocated_user_row_survives_but_pending_does_not(db):
    expires = seed_pending()
    store.delete_user(SEED)
    store.create_order('pending-pro', EMAIL, 'pro-shared-1m', '19', status='pending')
    store.set_meta('checkout.capacity.v1:keep-financial-record', json.dumps({'account':'paid-reserved-account','density':'solo'}))
    store.set_meta('checkout.capacity.v1:pending-pro', json.dumps({'account':'pending-reserved-account','density':'shared'}))
    assert store.purge_due_deletions(now=NOW) == 1
    rows = store.list_users()
    assert len(rows) == 1
    assert rows[0]['current_account'] == 'paid-reserved-account'
    assert rows[0]['plan_type'] == 'plus'
    with store._connect() as conn:
        assert store.deleted_seat_lease(conn, rows[0]['seed'], NOW) == {'until':expires+3*DAY,'density':'solo'}
    assert store.get_order('pending-pro')['status'] == 'expired'
