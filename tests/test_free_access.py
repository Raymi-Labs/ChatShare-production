"""Public Free access is registered, isolated and independent of paid supply."""
import pytest

from utils import chat_sessions, configs, store, usage_details
from test_memory_fixture_support import prepared_memory_off

NOW = 1_800_000_000
HOST = 'free.chatshare.test'
NONCE = 'synthetic-free-browser-nonce-32-bytes'


@pytest.fixture
def fleet(db, monkeypatch):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'chat_hosts', {'free': HOST, 'plus': 'plus.chatshare.test'})
    for n in range(5):
        store.upsert_account(f'free-{n}', status='healthy', plan_type='free')
        prepared_memory_off(f'free-{n}', now=NOW)
    store.upsert_account('paid', status='healthy', plan_type='plus')
    prepared_memory_off('paid', now=NOW)


def user(n):
    email = f'free-{n}@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed=f'seed-{n}',
                                 status='active', trial_tier='plus', trial_total=3)
    store.create_user_session(f'device-{n}', email, now=NOW, expires_at=NOW + 3600)
    return email


def session(n):
    code = chat_sessions.issue_exchange(f'device-{n}', 'free', HOST, NONCE, now=NOW)
    assert code
    secret = chat_sessions.consume_exchange(code, HOST, NONCE, now=NOW)
    assert secret
    return secret, chat_sessions.authorize_session(secret, HOST, now=NOW)


def test_100_registered_users_share_five_accounts_without_seats_or_trial_charges(fleet):
    accounts = set()
    for n in range(100):
        user(n)
        _, context = session(n)
        accounts.add(context['account_id'])
        rid = usage_details.start(user_id=context['user_id'], entitlement_id='free',
                                  account_id=context['account_id'], generation=context['generation'], now=NOW)
        assert usage_details.finish(rid, outcome='success', now=NOW)
    assert len(accounts) == 5
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0
        assert conn.execute('SELECT SUM(used) FROM trial_grants').fetchone()[0] == 0


def test_binding_stable_and_failure_moves_only_on_reentry(fleet):
    user(0)
    secret, context = session(0)
    assert session(0)[1] == context
    with store._connect() as conn:
        conn.execute("UPDATE accounts SET status='disabled' WHERE account_id=?", (context['account_id'],))
    assert chat_sessions.authorize_session(secret, HOST, now=NOW) is None
    _, replacement = session(0)
    assert replacement['account_id'] != context['account_id']
    assert replacement['generation'] == context['generation'] + 1
    assert chat_sessions.authorize_session(secret, HOST, now=NOW) is None


def test_free_does_not_grant_anonymous_wrong_host_or_disabled_access(fleet):
    assert chat_sessions.issue_exchange('unknown', 'free', HOST, NONCE, now=NOW) is None
    user(0)
    secret, _ = session(0)
    assert chat_sessions.issue_exchange('device-0', 'free', 'plus.chatshare.test', NONCE, now=NOW) is None
    assert chat_sessions.authorize_session(secret, 'plus.chatshare.test', now=NOW) is None
    with store._connect() as conn:
        conn.execute("UPDATE user_auth SET status='disabled'")
    assert chat_sessions.authorize_session(secret, HOST, now=NOW) is None


def test_empty_free_pool_never_borrows_paid_supply(fleet):
    user(0)
    with store._connect() as conn:
        conn.execute("UPDATE accounts SET status='disabled' WHERE plan_type='free'")
    assert chat_sessions.issue_exchange('device-0', 'free', HOST, NONCE, now=NOW) is None


def test_shared_account_history_is_private(fleet):
    from gateway import chat_access
    with store._connect() as conn:
        conn.execute("UPDATE accounts SET status='disabled' WHERE token IN ('free-1','free-2','free-3','free-4')")
    user(0)
    user(1)
    first, second = session(0)[1], session(1)[1]
    assert first['account_id'] == second['account_id']
    marker = chat_access._current.set(chat_access.ChatAccess(**first))
    try:
        assert chat_access.save_conversation(chat_access.current().owner, 'private-conversation', 'Private', '2026-09-22')
        assert len(chat_access.history()) == 1
        chat_access._current.set(chat_access.ChatAccess(**second))
        assert chat_access.history() == []
        assert not chat_access.save_conversation(chat_access.current().owner, 'private-conversation', 'Stolen', '2026-09-22')
    finally:
        chat_access._current.reset(marker)


def test_rotated_credential_and_reopen_preserve_binding(fleet):
    user(0)
    secret, context = session(0)
    token = store.get_account_snapshot(account_id=context['account_id'])['token']
    assert store.rename_account(token, 'rotated-free')
    store.init_db()
    assert chat_sessions.authorize_session(secret, HOST, now=NOW) == context
    assert session(0)[1] == context


def test_revoked_website_device_revokes_free_cookie(fleet):
    user(0)
    secret, _ = session(0)
    with store._connect() as conn:
        conn.execute('UPDATE user_sessions SET revoked_at=?', (NOW,))
    assert chat_sessions.authorize_session(secret, HOST, now=NOW) is None


def test_free_uses_shared_surface_and_never_creates_trial_reservation(fleet):
    from gateway import account_surface, chat_access
    user(0)
    _, context = session(0)
    marker = chat_access._current.set(chat_access.ChatAccess(**context))
    try:
        assert not account_surface.is_exclusive()
    finally:
        chat_access._current.reset(marker)
    from utils import pool_inventory
    inventory = pool_inventory.snapshot(now=NOW)
    assert inventory['free_supply']['mounts'] == 1
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM trial_reservations').fetchone()[0] == 0


def test_paused_free_accounts_reject_new_mounts(fleet):
    from utils import pool_inventory
    with store._connect() as conn:
        ids = [r[0] for r in conn.execute("SELECT account_id FROM accounts WHERE plan_type='free'")]
    for aid in ids:
        pool_inventory.control(aid, 'pause')
    user(0)
    assert chat_sessions.issue_exchange('device-0', 'free', HOST, NONCE, now=NOW) is None


def test_periodic_memory_check_expiry_does_not_log_out_active_session(fleet):
    user(0)
    secret, context = session(0)
    assert chat_sessions.authorize_session(secret, HOST, now=NOW + 1801) == context
    # Shared settings no longer gate either existing or new Free sessions.
    assert chat_sessions.issue_exchange('device-0', 'free', HOST, NONCE, now=NOW + 1801)


def test_prepared_repeat_never_reassigns_unhealthy_free_mount(fleet):
    import hashlib
    user(0)
    secret, context = session(0)
    digest = hashlib.sha256(b'device-0').hexdigest()
    assert chat_sessions.authorize_repeat_entry(secret, HOST, 'free', digest,
                                                now=NOW, read_only=True) == context
    with store._connect() as conn:
        conn.execute("UPDATE accounts SET status='disabled' WHERE account_id=?", (context['account_id'],))
        before = conn.execute("SELECT key,value FROM meta WHERE key LIKE 'chat.free-access.v1:%'").fetchall()
    assert chat_sessions.authorize_repeat_entry(secret, HOST, 'free', digest,
                                                now=NOW, read_only=True) is None
    with store._connect() as conn:
        assert conn.execute("SELECT key,value FROM meta WHERE key LIKE 'chat.free-access.v1:%'").fetchall() == before
