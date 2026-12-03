"""TC015: real first-event facts, owner-scoped commerce and onboarding affordances.

Mounts the optional dedicated gateway.onboarding_commerce.router, never requires
admin routes to live on usage.router. Product handlers/auth, SQLite, trial writes
and verified receipts stay real. Missing features produce RED, never skip/xfail.
Leader-approved window.basis='first_event': count each user's first real event
inside [since,until), independently per stage; this is NOT a signup cohort rate.
Onboarding HTML checks prove affordances/examples only; actual skip persistence
and help reopening require browser proof and cannot be certified by this file.
"""
from contextlib import contextmanager
import csv
import importlib
import io
from pathlib import Path
import sqlite3
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import app
from gateway import admin, saas, usage_details as usage_routes, user
from utils import audit, configs, experience_tasks as tasks, payment, store, trials
from test_memory_fixture_support import prepared_memory_off

NOW = 1_800_000_000
DAY = 86400
EMAIL = 'commerce-owner@example.test'
OTHER = 'commerce-peer@example.test'
SEED = 'commerce-owner-seed'
OTHER_SEED = 'commerce-peer-seed'
ADMIN = {'cookie': 'admin_auth=test-admin-password'}
CLOCK = [NOW]


def _cookie(email=EMAIL, sid='commerce-owner-device'):
    return {'cookie': configs.user_session_cookie + '=' + user._issue_session(email, pw_version=1, sid=sid)}


@pytest.fixture
def surface(db, monkeypatch, tmp_path):
    CLOCK[0] = NOW
    monkeypatch.setattr(time, 'time', lambda: CLOCK[0])
    monkeypatch.setattr(configs, 'audit_db_path', str(tmp_path / 'audit.db'))
    monkeypatch.setattr(admin, 'admin_password', 'test-admin-password')
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    monkeypatch.setattr(app.templates.env.loader, 'searchpath', [str(Path(__file__).resolve().parents[3] / 'templates')])
    app.templates.env.cache.clear()
    for email, seed, sid in ((EMAIL, SEED, 'commerce-owner-device'), (OTHER, OTHER_SEED, 'commerce-peer-device')):
        store.create_user_with_trial(email, password_hash='synthetic', seed=seed, status='active',
                                     trial_tier='plus', trial_total=3)
        assert store.create_user_session(sid, email, now=NOW, expires_at=NOW + 30 * DAY)
        store.upsert_user(seed, current_account='synthetic-commerce-account', plan_type='plus', status='trial')
    store.upsert_account('synthetic-commerce-account', plan_type='plus', status='healthy')
    prepared_memory_off('synthetic-commerce-account', now=NOW)
    api = FastAPI()
    try:
        commerce = importlib.import_module('gateway.onboarding_commerce')
    except ModuleNotFoundError as exc:
        if exc.name != 'gateway.onboarding_commerce':
            raise  # Broken dependencies must not masquerade as an absent feature.
    else:
        api.include_router(commerce.router)
    api.add_api_route('/dashboard', saas.dashboard_page, methods=['GET'])
    api.add_api_route('/wallet', saas.wallet_page, methods=['GET'])
    api.add_api_route('/help', saas.help_page, methods=['GET'])
    api.include_router(usage_routes.router)
    return TestClient(api, raise_server_exceptions=False)


def require_route(client, path):
    assert any(getattr(route, 'path', '') == path for route in client.app.routes), 'Missing commerce route: ' + path


def funnel(client, since=NOW, until=NOW + DAY):
    require_route(client, '/admin/api/funnel')
    response = client.get('/admin/api/funnel', headers=ADMIN, params={'since': since, 'until': until})
    assert response.status_code == 200, response.text
    value = response.json()
    assert value['window']['since'] == since and value['window']['until'] == until
    assert value['window']['basis'] == 'first_event', 'Stage-first event windows must not pretend to be cohort conversion rates'
    return value


def _real_paid(email=EMAIL, order_id='commerce-paid', paid_at=NOW):
    CLOCK[0] = paid_at
    store.create_order(order_id, email, 'plus-shared-1d', '39', payment_provider='epay', currency='CNY')
    receipt = payment.VerifiedPaymentReceipt(order_id=order_id, provider='epay',
        transaction_id='txn-' + order_id, amount_minor=3900, currency='CNY', paid_at=paid_at,
        time_source='provider_callback')
    assert store.settle_verified_payment(receipt, now=paid_at)
    assert store.get_order(order_id)['status'] == 'paid'
    return receipt


def _trial(attempt_id, admitted_at=NOW, submitted_at=NOW, delivered_at=NOW, kind='chat'):
    CLOCK[0] = admitted_at
    prepared_memory_off('synthetic-commerce-account', now=admitted_at)
    reservation = trials.reserve(SEED)
    assert reservation
    tasks.attach_attempt(attempt_id, email=EMAIL, seed=SEED,
        account_id=store.get_account('synthetic-commerce-account')['account_id'],
        reservation_id=reservation, kind=kind, now=admitted_at)
    lease = tasks.acquire_lease(attempt_id, owner='tc015', now=admitted_at, ttl=10 * DAY)
    if submitted_at is not None:
        CLOCK[0] = submitted_at
        assert tasks.record_submission(attempt_id, lease, now=submitted_at)
    if delivered_at is not None:
        CLOCK[0] = delivered_at
        assert tasks.observe(attempt_id, lease, status='completed', result_body='PRIVATE_REPORT', now=delivered_at)
        assert tasks.finish_delivery(attempt_id, complete=True, now=delivered_at)
    return lease


def csv_rows(response):
    assert response.status_code == 200, response.text
    assert 'text/csv' in response.headers.get('content-type', '')
    assert 'attachment' in response.headers.get('content-disposition', '')
    assert 'PRIVATE_REPORT' not in response.text and 'synthetic-commerce-account' not in response.text
    return list(csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))))


@contextmanager
def deny_table_reads(monkeypatch, table):
    real = store._connect
    faults = []
    def connect():
        conn = real()
        def authorize(action, name, *rest):
            if action == sqlite3.SQLITE_READ and name == table:
                faults.append(name)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorize)
        return conn
    with monkeypatch.context() as patch:
        patch.setattr(store, '_connect', connect)
        yield faults


def test_existing_first_run_guide_still_renders_for_authenticated_new_user(surface):
    response = surface.get('/dashboard', headers=_cookie())
    assert response.status_code == 200
    assert 'data-first-run-guide' in response.text and 'href="/store"' in response.text


def test_onboarding_skip_and_reopen_affordances_need_later_browser_proof(surface):
    page = surface.get('/dashboard', headers=_cookie()).text
    assert 'data-onboarding-skip' in page
    assert 'data-onboarding-reopen' in surface.get('/help', headers=_cookie()).text


def test_onboarding_offers_both_chat_and_research_examples(surface):
    page = surface.get('/dashboard', headers=_cookie()).text + surface.get('/help', headers=_cookie()).text
    assert '普通聊天示例' in page
    assert '深度研究示例' in page or 'Deep Search 示例' in page


def test_real_trial_and_verified_payment_controls(surface):
    _trial('control')
    receipt = _real_paid()
    store.settle_verified_payment(receipt, now=NOW)  # Replay may return False: it must not duplicate.
    assert trials.trial_state(EMAIL, strict=True)['used'] == 1
    with store._connect() as conn:
        assert conn.execute('SELECT count(*) FROM payment_receipts WHERE order_id=?', (receipt.order_id,)).fetchone()[0] == 1
        assert conn.execute('SELECT count(*) FROM experience_tasks').fetchone()[0] == 1


def test_funnel_deduplicates_users_across_successes_receipt_replay_and_renewal(surface):
    _trial('first-success', submitted_at=NOW + 1, delivered_at=NOW + 2)
    _trial('second-success', admitted_at=NOW + DAY, submitted_at=NOW + DAY + 1, delivered_at=NOW + DAY + 2)
    first = _real_paid(order_id='first-payment', paid_at=NOW + 2 * DAY)
    _real_paid(order_id='renewal-payment', paid_at=NOW + 3 * DAY)
    store.settle_verified_payment(first, now=NOW + 3 * DAY)
    all_events = funnel(surface, NOW, NOW + 4 * DAY)
    assert all_events['counts'] == {'registered': 2, 'trial_started': 1, 'trial_succeeded': 1, 'first_paid': 1}
    assert funnel(surface, NOW + DAY, NOW + 2 * DAY)['counts'] == {
        'registered': 0, 'trial_started': 0, 'trial_succeeded': 0, 'first_paid': 0}
    assert funnel(surface, NOW + 3 * DAY, NOW + 4 * DAY)['counts']['first_paid'] == 0


def test_funnel_uses_submission_and_delivery_days_not_admission_or_last_update(surface):
    lease = _trial('dated-research', submitted_at=NOW + DAY, delivered_at=None, kind='research')
    for at in (NOW + DAY + 60, NOW + DAY + 120):
        assert tasks.observe('dated-research', lease, status='running', progress_marker=str(at), now=at)
    assert tasks.observe('dated-research', lease, status='completed', result_body='PRIVATE_REPORT', now=NOW + 2 * DAY)
    assert tasks.finish_delivery('dated-research', complete=True, now=NOW + 2 * DAY + 1)
    assert not tasks.record_submission('dated-research', lease, now=NOW + 3 * DAY)
    assert not tasks.finish_delivery('dated-research', complete=True, now=NOW + 3 * DAY)
    tasks.release_lease('dated-research', lease, scanned_at=NOW + 3 * DAY)
    CLOCK[0] = NOW + 4 * DAY
    assert funnel(surface, NOW, NOW + DAY)['counts'] == {
        'registered': 2, 'trial_started': 0, 'trial_succeeded': 0, 'first_paid': 0}
    assert funnel(surface, NOW + DAY, NOW + 2 * DAY)['counts']['trial_started'] == 1
    assert funnel(surface, NOW + DAY, NOW + 2 * DAY)['counts']['trial_succeeded'] == 0
    assert funnel(surface, NOW + 2 * DAY, NOW + 3 * DAY)['counts']['trial_succeeded'] == 1
    assert funnel(surface, NOW + 3 * DAY, NOW + 4 * DAY)['counts'] == {
        'registered': 0, 'trial_started': 0, 'trial_succeeded': 0, 'first_paid': 0}


def test_historical_missing_event_times_stay_nullable_and_unknown(surface):
    _trial('historical-without-timestamps')
    with store._connect() as conn:
        columns = {row[1] for row in conn.execute('PRAGMA table_info(experience_tasks)')}
        assert {'submitted_at', 'delivered_at'} <= columns, 'Real event timestamps require durable nullable storage'
        # Explicit legacy fixture: old rows lack the newly introduced facts.
        conn.execute('UPDATE experience_tasks SET submitted_at=NULL,delivered_at=NULL,created_at=?,updated_at=?', (NOW, NOW))
        conn.execute('UPDATE user_auth SET updated_at=?', (NOW + DAY,))
    value = funnel(surface, NOW, NOW + 2 * DAY)
    assert value['unknown_history'] is True
    assert value['counts']['trial_started'] == value['counts']['trial_succeeded'] == 0
    with store._connect() as conn:
        assert conn.execute('SELECT submitted_at,delivered_at FROM experience_tasks').fetchone() == (None, None)


def test_admission_failure_cancellation_and_legacy_paid_status_do_not_fake_conversion(surface):
    lease = _trial('never-submitted', submitted_at=None, delivered_at=None)
    assert tasks.fail('never-submitted', lease, reason='cancelled', execution_ended=True, now=NOW)
    store.create_order('legacy-unverified', EMAIL, 'plus-shared-1d', '39')
    assert store.activate_order('legacy-unverified', NOW + DAY)
    value = funnel(surface)
    assert value['counts']['trial_started'] == value['counts']['trial_succeeded'] == value['counts']['first_paid'] == 0
    assert value['unknown_history'] is True


@pytest.mark.parametrize('path', ['/admin/api/funnel', '/admin/api/orders/export.csv'])
def test_admin_routes_reject_anonymous_user_cookie_and_disallowed_ip(surface, monkeypatch, path):
    require_route(surface, path)
    assert surface.get(path, headers={'cookie':''}).status_code in (401,403)
    assert surface.get(path, headers=_cookie()).status_code in (401,403)
    monkeypatch.setattr(admin, 'admin_ip_whitelist', ['192.0.2.1'])
    monkeypatch.setattr(admin, 'admin_ip_whitelist_dryrun', False)
    monkeypatch.setattr(admin, 'admin_ip_whitelist_bypass_file', '')
    assert surface.get(path, headers=ADMIN).status_code == 403


def test_owner_order_query_and_csv_share_filter_and_never_accept_foreign_email(surface):
    _real_paid(order_id='owner-paid')
    _real_paid(OTHER, order_id='foreign-paid')
    store.create_order('owner-pending', EMAIL, 'plus-shared-1d', '39')
    require_route(surface, '/api/orders')
    require_route(surface, '/wallet/export.csv')
    filters = {'status':'paid', 'since':NOW, 'until':NOW+1}
    response = surface.get('/api/orders', headers=_cookie(), params=filters)
    assert response.status_code == 200
    assert [r['order_id'] for r in response.json()['records']] == ['owner-paid']
    assert [r['order_id'] for r in csv_rows(surface.get('/wallet/export.csv', headers=_cookie(), params=filters))] == ['owner-paid']
    for path in ('/api/orders','/wallet/export.csv'):
        assert surface.get(path,headers={'cookie':''}).status_code in (401,403)
        response = surface.get(path, headers=_cookie(), params={**filters,'email':OTHER})
        assert response.status_code in (200,400,403)
        assert 'foreign-paid' not in response.text and OTHER not in response.text
    assert csv_rows(surface.get('/wallet/export.csv',headers=_cookie(),params={'order_id':'foreign-paid'})) == []


@pytest.mark.parametrize('order_id', ['=SUM(1,2)','+formula','-formula','@formula','  =formula'])
def test_owner_csv_really_escapes_owned_formula_ids(surface,order_id):
    store.create_order(order_id, EMAIL, 'plus-shared-1d', '39')
    rows = csv_rows(surface.get('/wallet/export.csv', headers=_cookie(), params={'order_id':order_id}))
    assert len(rows) == 1 and rows[0]['order_id'] == "'" + order_id


def test_admin_filtered_export_audits_exact_exported_count(surface):
    _real_paid(order_id='owner-paid')
    _real_paid(OTHER,order_id='foreign-paid')
    require_route(surface,'/admin/api/orders/export.csv')
    before = [e for e in audit.recent() if e['action']=='orders.export']
    rows = csv_rows(surface.get('/admin/api/orders/export.csv', headers=ADMIN, params={'email':OTHER,'status':'paid'}))
    assert [r['order_id'] for r in rows] == ['foreign-paid']
    events = [e for e in audit.recent() if e['action']=='orders.export']
    assert len(events) == len(before)+1
    assert events[0]['ok'] and events[0]['actor']
    count = events[0]['detail'].get('count')
    assert type(count) in (str,int) and str(count)=='1'
    assert events[0]['detail']['source']=='admin'


@pytest.mark.parametrize('path,auth', [('/wallet/export.csv',False),('/admin/api/orders/export.csv',True)])
def test_export_real_orders_read_error_is_not_an_empty_success(surface,monkeypatch,path,auth):
    require_route(surface,path)
    with deny_table_reads(monkeypatch,'orders') as faults:
        response = surface.get(path,headers=ADMIN if auth else _cookie())
    assert faults
    assert response.status_code == 503
    assert 'text/csv' not in response.headers.get('content-type','')
    assert 'attachment' not in response.headers.get('content-disposition','')


def test_export_real_audit_write_failure_prevents_download(surface):
    _real_paid()
    require_route(surface,'/admin/api/orders/export.csv')
    assert audit.record('fixture')
    with sqlite3.connect(configs.audit_db_path) as conn:
        conn.execute("CREATE TRIGGER deny_audit BEFORE INSERT ON audit_events BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
    response = surface.get('/admin/api/orders/export.csv',headers=ADMIN)
    assert response.status_code == 503
    assert 'text/csv' not in response.headers.get('content-type','')
    assert 'attachment' not in response.headers.get('content-disposition','')
    assert not any(e['action']=='orders.export' and e['ok'] for e in audit.recent())


def test_existing_usage_csv_keeps_scope_and_requires_login(surface):
    assert surface.get('/usage/export.csv', headers={'cookie':''}).status_code in (401,403)
    response = surface.get('/usage/export.csv', headers=_cookie())
    assert csv_rows(response) == []
    assert 'request_id' in response.text and OTHER not in response.text
