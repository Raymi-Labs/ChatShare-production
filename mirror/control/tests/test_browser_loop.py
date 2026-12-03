import importlib.util
from pathlib import Path
import sys
import pytest


def test_browser_worker_cannot_consume_lifecycle_jobs():
    root = Path(__file__).resolve().parents[1] / 'worker'
    sys.path.insert(0, str(root))
    try:
        spec = importlib.util.spec_from_file_location('browser_loop_test', root / 'browser_loop.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        kinds = module.browser_kinds({})
        assert 'chrome.st' in kinds
        assert 'chrome.keepalive' in kinds
        assert kinds and all(k.startswith('chrome.') for k in kinds)
        with pytest.raises(ValueError, match='must_not_have_slot_controller'):
            module.browser_kinds({'slot_controller': {'enabled': True}})
    finally:
        sys.path.remove(str(root))


def test_schedule_keepalive_enqueues_stale_accounts(tmp_path):
    """Accounts with no credentials or stale credentials get a keepalive job."""
    import sqlite3, time, json
    from mirror_control.db import Db
    from mirror_control.slot_observability import schedule_keepalive_on, KEEPALIVE_INTERVAL

    db_path = str(tmp_path / 'mirror.sqlite3')
    db = Db(db_path)
    db.migrate()

    now = int(time.time())
    stale_time = now - KEEPALIVE_INTERVAL - 100   # definitely overdue
    fresh_time = now - 100                         # recently captured

    with db.write() as conn:
        # Account A: no credentials at all → should get keepalive
        conn.execute(
            "INSERT INTO accounts(account_id,tier,purpose,status,slot_id,"
            "slot_webchat,slot_webchat_id,client_profile_source,revision,"
            "serving_revision,binding_revision,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ('acct-a','plus','paid','active','slot-1',
             'http://host','wcid-a','linux-chrome',1,1,1,now,now))

        # Account B: stale credentials → should get keepalive
        conn.execute(
            "INSERT INTO accounts(account_id,tier,purpose,status,slot_id,"
            "slot_webchat,slot_webchat_id,client_profile_source,revision,"
            "serving_revision,binding_revision,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ('acct-b','plus','paid','active','slot-1',
             'http://host','wcid-b','linux-chrome',1,1,1,now,now))
        conn.execute(
            "INSERT INTO account_credentials(account_id,version,session_token,"
            "access_token,jar,user_agent,created_at,originator) VALUES (?,?,?,?,?,?,?,?)",
            ('acct-b',1,'','','{}','ua',stale_time,'chatgpt.com'))

        # Account C: fresh credentials → should NOT get keepalive
        conn.execute(
            "INSERT INTO accounts(account_id,tier,purpose,status,slot_id,"
            "slot_webchat,slot_webchat_id,client_profile_source,revision,"
            "serving_revision,binding_revision,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ('acct-c','plus','paid','active','slot-1',
             'http://host','wcid-c','linux-chrome',1,1,1,now,now))
        conn.execute(
            "INSERT INTO account_credentials(account_id,version,session_token,"
            "access_token,jar,user_agent,created_at,originator) VALUES (?,?,?,?,?,?,?,?)",
            ('acct-c',1,'','','{}','ua',fresh_time,'chatgpt.com'))

    with db.write() as conn:
        enqueued = schedule_keepalive_on(conn, now)

    assert enqueued == 2  # A and B, not C

    with db.write() as conn:
        jobs = conn.execute(
            "SELECT payload_json FROM jobs WHERE kind='chrome.keepalive'"
        ).fetchall()
    refs = {json.loads(j['payload_json'])['ref'] for j in jobs}
    assert refs == {'wcid-a', 'wcid-b'}
    assert 'wcid-c' not in refs

    db.close()


def test_schedule_keepalive_skips_already_queued(tmp_path):
    """Accounts with an existing queued chrome.* job are skipped."""
    import sqlite3, time, json, secrets
    from mirror_control.db import Db
    from mirror_control.slot_observability import schedule_keepalive_on, KEEPALIVE_INTERVAL, enqueue_on

    db_path = str(tmp_path / 'mirror.sqlite3')
    db = Db(db_path)
    db.migrate()
    now = int(time.time())

    with db.write() as conn:
        conn.execute(
            "INSERT INTO accounts(account_id,tier,purpose,status,slot_id,"
            "slot_webchat,slot_webchat_id,client_profile_source,revision,"
            "serving_revision,binding_revision,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ('acct-d','plus','paid','active','slot-1',
             'http://host','wcid-d','linux-chrome',1,1,1,now,now))
        # Already has a queued chrome.keepalive for this ref
        enqueue_on(conn, 'chrome.keepalive', 'wcid-d', 'test', now)
        enqueued = schedule_keepalive_on(conn, now)

    assert enqueued == 0
    db.close()

