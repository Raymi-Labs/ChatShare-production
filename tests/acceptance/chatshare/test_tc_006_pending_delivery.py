"""TC-006 recovery: verified money awaiting its first formal Seat is retried.

Real SQLite receipts, windows, qualification evidence and allocation predicates;
no external payments or Memory network probes. The approved async runner is an
explicit writer. Entitlement reads remain read-only. Startup registration is
checked with a captured scheduler, not a live timer or the browser.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

import app  # noqa: F401 -- initialize route modules before startup inspection
from utils import configs, entitlement_store, payment, plans, seat_store, store

NOW = 1_800_000_000
DAY = 86400
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 1)


def runner():
    fn = getattr(entitlement_store, 'activate_pending_entitlements', None)
    assert inspect.iscoroutinefunction(fn), 'TC-006 needs the explicit async pending-delivery runner'
    return fn


def scan(now=NOW):
    return asyncio.run(runner()(now=now))


def account(token='plus-account', tier='plus', ready=False):
    store.upsert_account(token, plan_type=tier, status='healthy')
    if ready:
        prepared_memory_off(token, now=NOW)
    return store.get_account(token)['account_id']


def buyer(name):
    email = name + '@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed=name,
                                 status='active', trial_tier='plus', trial_total=0)
    return email


def paid(oid, email, *, tier='plus', density='shared', paid_at=NOW):
    pid = tier + '-' + density + '-1d'
    price = plans.plan_detail(pid)['price']
    amount = int(Decimal(str(price)) * 100)
    store.create_order(oid, email, pid, str(price),
                       payment_provider='epay', payment_method='alipay', currency='CNY')
    assert store.settle_verified_payment(payment.VerifiedPaymentReceipt(
        order_id=oid, provider='epay', transaction_id='txn-' + oid,
        amount_minor=amount, currency='CNY', paid_at=paid_at,
        time_source='' if paid_at is None else 'provider_callback'), now=NOW)


def item(email, tier='plus', now=NOW):
    return next(row for row in entitlement_store.list_user_entitlements(email, now)['entitlements']
                if row['tier'] == tier)


def seat(email, tier='plus'):
    with store._connect() as conn:
        return seat_store.for_user_tier(conn, email, tier)


def money(oid):
    row = store.get_order(oid, strict=True)
    return {key: row[key] for key in ('amount_minor', 'currency', 'verified_paid_at',
                                     'service_start_at', 'expires_at', 'payment_time_source')}


def test_health_recovery_delivers_without_resetting_time_and_process_restart_is_idempotent():
    aid = account()
    store.set_account_status('plus-account', 'unhealthy')
    email = buyer('recovered')
    paid('recovered-order', email)
    before = money('recovered-order')
    scan()
    assert item(email)['status'] == 'pending_activation' and seat(email) is None
    store.set_account_status('plus-account', 'healthy')
    scan(NOW + 600)
    assert item(email, now=NOW + 600)['status'] == 'active'
    bound = seat(email)
    assert bound.account_id == aid
    assert store.get_order('recovered-order')['activation_status'] == 'active'
    assert money('recovered-order') == before
    code = '''import asyncio,json,sys
sys.path.insert(0,sys.argv[1])
from dataclasses import asdict
from utils import store,entitlement_store,seat_store
store._DB_PATH=sys.argv[2]
store._INITIALIZED=False
store.init_db()
asyncio.run(entitlement_store.activate_pending_entitlements(now=int(sys.argv[3])))
with store._connect() as conn:
 print("SEAT_RESULT="+json.dumps(asdict(seat_store.for_user_tier(conn,sys.argv[4],"plus"))))
'''
    result = subprocess.run([sys.executable, '-c', code, str(ROOT), store._DB_PATH,
                             str(NOW + 601), email], capture_output=True, text=True, timeout=25,
                            env={**os.environ, 'PYTHON_DOTENV_DISABLED': '1', 'FLEET_DB_PATH': store._DB_PATH})
    assert result.returncode == 0, result.stderr[-2000:]
    restored = json.loads(next(line.split('=', 1)[1] for line in result.stdout.splitlines()
                               if line.startswith('SEAT_RESULT=')))
    assert restored['entitlement_id'] == bound.entitlement_id
    assert restored['account_id'] == aid and restored['generation'] == bound.generation
    assert money('recovered-order') == before


def test_overlapping_recovery_runs_do_not_oversell_or_duplicate_seats():
    account(ready=True)
    emails = [buyer('capacity-' + str(index)) for index in range(2)]
    for index, email in enumerate(emails):
        paid('capacity-order-' + str(index), email, density='solo')
    runner()  # fail on the missing approved seam, before starting any threads
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _: scan(), range(2)))
    assert sorted(item(email)['status'] for email in emails) == ['active', 'pending_activation']
    assert sum(seat(email) is not None for email in emails) == 1
    scan()
    assert sum(seat(email) is not None for email in emails) == 1
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 1


def test_existing_faulty_binding_is_not_migrated_and_other_tier_still_delivers():
    original_aid = account('original-plus', ready=True)
    email = buyer('dual-tier')
    paid('plus-order', email)
    entitlement_store.activate_entitlement(email, item(email)['entitlement_id'], NOW)
    original = seat(email)
    assert original.account_id == original_aid
    store.upsert_account('original-plus', status='unhealthy')
    account('replacement-plus', ready=True)
    pro_aid = account('ready-pro', tier='pro', ready=True)
    paid('pro-order', email, tier='pro')
    scan()
    assert seat(email) == original, 'a background retry is not permission for fault migration'
    assert item(email)['status'] == 'pending_activation'
    assert item(email, 'pro')['status'] == 'active'
    assert seat(email, 'pro').account_id == pro_aid


def test_unverified_time_refunded_expired_and_suspended_orders_never_activate():
    account(ready=True)
    cases = {name: buyer(name) for name in ('unknown-time', 'refunded', 'expired', 'suspended')}
    paid('unknown-time', cases['unknown-time'], paid_at=None)
    paid('refunded', cases['refunded'])
    assert store.claim_order_refund('refunded')
    assert store.resolve_order_refund('refunded', refunded=True)
    paid('expired', cases['expired'], paid_at=NOW - DAY)
    paid('suspended', cases['suspended'])
    store.upsert_user_auth(cases['suspended'], status='suspended')
    before = {oid: money(oid) for oid in cases}
    scan()
    for oid, email in cases.items():
        assert seat(email) is None
        assert money(oid) == before[oid]
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0


def test_one_activation_failure_does_not_abort_other_pending_users(monkeypatch):
    account('plus-ready', ready=True)
    account('pro-ready', tier='pro', ready=True)
    broken, healthy = buyer('a-broken'), buyer('z-healthy')
    paid('a-broken', broken)
    paid('z-healthy', healthy, tier='pro')
    real_activate = entitlement_store.activate_entitlement
    attempted = []

    def one_failure(email, entitlement_id, now=None):
        attempted.append(email)
        if email == broken:
            raise store.StoreError('synthetic one-owner activation failure')
        return real_activate(email, entitlement_id, now)

    monkeypatch.setattr(entitlement_store, 'activate_entitlement', one_failure)
    scan()
    assert broken in attempted and healthy in attempted
    assert seat(broken) is None
    assert item(healthy, 'pro')['status'] == 'active'


def test_projection_after_memory_recovery_remains_read_only_control():
    account()
    email = buyer('reader')
    paid('reader', email)
    before = store.get_order('reader', strict=True)
    prepared_memory_off('plus-account', now=NOW)
    for _ in range(3):
        assert item(email)['status'] == 'pending_activation'
    assert seat(email) is None
    assert store.get_order('reader', strict=True) == before


def test_existing_explicit_activation_recovery_control():
    aid = account()
    store.set_account_status('plus-account', 'unhealthy')
    email = buyer('explicit')
    paid('explicit', email)
    eid = item(email)['entitlement_id']
    assert entitlement_store.activate_entitlement(email, eid, NOW)['status'] == 'pending_activation'
    store.set_account_status('plus-account', 'healthy')
    assert entitlement_store.activate_entitlement(email, eid, NOW)['status'] == 'active'
    assert seat(email).account_id == aid


def test_startup_registers_pending_delivery_runner_without_network(monkeypatch):
    from api import chat2api
    from gateway import admin_config, user
    from utils import acceptance_fixtures, seed_lifecycle, trials
    fn = runner()
    jobs = []

    class CapturedScheduler:
        started = False

        def add_job(self, *args, **kwargs):
            jobs.append(kwargs)

        def start(self):
            self.started = True

    async def noop():
        return None

    scheduler = CapturedScheduler()
    monkeypatch.setattr(chat2api, 'scheduler', scheduler)
    monkeypatch.setattr(chat2api, 'initialize_from_env', lambda: None)
    monkeypatch.setattr(admin_config, 'load_persisted_config', lambda: None)
    monkeypatch.setattr(trials, 'recover_orphan_reservations', lambda: None)
    monkeypatch.setattr(seed_lifecycle, 'freeze_expired_seeds', lambda: None)
    monkeypatch.setattr(user, 'purge_deleted_accounts', lambda: None)
    monkeypatch.setattr(chat2api.antiban, 'init', noop)
    monkeypatch.setattr(chat2api, 'scheduled_refresh', False)
    monkeypatch.setattr(chat2api, 'enable_session_sticky', False)
    monkeypatch.setattr(configs, 'enable_antiban', False)
    monkeypatch.setattr(acceptance_fixtures, 'enabled', lambda: False)
    monkeypatch.setattr(acceptance_fixtures, 'spec_path', lambda: '')
    account(ready=True)
    email = buyer('startup')
    paid('startup', email)
    asyncio.run(chat2api.app_start())
    matching = [job for job in jobs if job.get('func') is fn]
    assert scheduler.started and len(matching) == 1
    assert matching[0]['trigger'] == 'interval'
    asyncio.run(matching[0]['func'](now=NOW))
    assert item(email)['status'] == 'active'
