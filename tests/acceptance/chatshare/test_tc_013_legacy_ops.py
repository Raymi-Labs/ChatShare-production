"""TC013: legacy writes cannot bypass explicit previewed entitlement operations.

Real dual-tier payments, Seats, usage/task writers, authentication and CSRF.
The Leader-approved migration response is 409 with an explanatory operations
link; lookup returns matched_request={request_id, entitlement_id, source}.
These HTTP/SQL proofs do not certify rendered browser interactions.
"""
from decimal import Decimal
from pathlib import Path
import re
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader

from app import templates
from gateway import admin, admin_users, admin_entitlement_ops, user
from utils import (audit, configs, entitlement_store, experience_tasks as tasks,
                   payment, plans, store, trials, usage_details)
from test_memory_fixture_support import prepared_memory_off

NOW = 1_800_000_000
ROOT = '/admin/api/entitlement-ops/lookup'
OWNER = 'dual-ops-owner@example.test'
TRIAL = 'trial-ops-owner@example.test'
TOKEN = 'PRIVATE_UPSTREAM_PLUS_TOKEN'
PRO_TOKEN = 'PRIVATE_UPSTREAM_PRO_TOKEN'
ADMIN = 'synthetic-ops-admin'


@pytest.fixture
def surface(db, monkeypatch, tmp_path):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(admin, 'admin_password', ADMIN)
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    monkeypatch.setattr(admin, 'admin_ip_whitelist_bypass_file', '')
    monkeypatch.setattr(admin, 'admin_ip_whitelist_dryrun', False)
    monkeypatch.setattr(admin, 'api_prefix', '')
    monkeypatch.setattr(configs, 'audit_db_path', str(tmp_path / 'audit.db'))
    monkeypatch.setattr(configs, 'app_env', 'test')
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[3] / 'templates')))
    admin.rate_limit_buckets.clear()
    for email, seed in ((OWNER, 'PRIVATE_PAID_SEED'), (TRIAL, 'PRIVATE_TRIAL_SEED')):
        store.create_user_with_trial(email, password_hash='synthetic', seed=seed,
                                     status='active', trial_tier='plus', trial_total=3)
        store.upsert_user(seed, plan_type='plus', current_account=TOKEN, status='active')
    for token, tier in ((TOKEN, 'plus'), (PRO_TOKEN, 'pro')):
        store.upsert_account(token, plan_type=tier, status='healthy')
        prepared_memory_off(token, now=NOW)
    for tier in ('plus', 'pro'):
        plan = tier + '-shared-1d'
        price = plans.plan_detail(plan)['price']
        store.create_order(tier + '-paid-order', OWNER, plan, str(price), payment_provider='epay', currency='CNY')
        receipt = payment.VerifiedPaymentReceipt(order_id=tier + '-paid-order', provider='epay',
            transaction_id=tier + '-verified-txn', amount_minor=int(Decimal(str(price)) * 100),
            currency='CNY', paid_at=NOW, time_source='provider_callback')
        assert store.settle_verified_payment(receipt, now=NOW)
        eid = entitlement(tier)['entitlement_id']
        assert entitlement_store.activate_entitlement(OWNER, eid, NOW)['status'] == 'active'
    # Initialize the same query schemas before the mutation snapshots.
    api = FastAPI()
    api.include_router(admin_entitlement_ops.router)
    api.add_api_route('/admin/users', admin_users.users_page, methods=['GET'])
    for path, handler in admin_users.WRITE_HANDLERS.items():
        api.add_api_route(path, handler, methods=['POST'])
    client = TestClient(api, raise_server_exceptions=False)
    client.cookies.set('admin_auth', ADMIN)
    client.cookies.set(configs.user_csrf_cookie, 'synthetic-csrf')
    assert client.get(ROOT, params={'query': OWNER}).status_code == 200
    yield client
    admin.rate_limit_buckets.clear()


def entitlement(tier):
    return next(x for x in entitlement_store.list_user_entitlements(OWNER, NOW)['entitlements'] if x['tier'] == tier)


def snapshot():
    with store._connect() as conn:
        return {table: sorted(conn.execute('SELECT * FROM ' + table).fetchall(), key=repr)
                for table in ('users', 'orders', 'user_entitlements', 'entitlement_seats',
                              'admin_entitlement_operations', 'admin_entitlement_events')}


def secrets_absent(text):
    for secret in (TOKEN, PRO_TOKEN, 'PRIVATE_PAID_SEED', 'PRIVATE_TRIAL_SEED',
                   'PRIVATE_REPORT_BODY', 'PRIVATE_UPSTREAM_TASK', 'PRIVATE_CONVERSATION'):
        assert secret not in text


@pytest.mark.parametrize('detail', [False, True])
def test_dual_entitlement_user_page_offers_explicit_operations_not_legacy_forms(surface, detail):
    params = {'user': audit.subject_id(OWNER)} if detail else {}
    response = surface.get('/admin/users', params=params)
    assert response.status_code == 200
    forms = re.findall(r'<form\b.*?</form>', response.text, re.I | re.S)
    assert not any('/admin/users/gift' in f or '/admin/users/unbind' in f for f in forms)
    tag = 'section' if detail else 'tr'
    own_area = re.search(r'<' + tag + r'\b[^>]*data-anon="' + audit.subject_id(OWNER)
                         + r'".*?</' + tag + '>', response.text, re.S)
    assert own_area and '/admin/entitlement-ops' in own_area.group(0)
    assert '/admin/users/status' in response.text
    assert OWNER not in response.text
    secrets_absent(response.text)


@pytest.mark.parametrize('path', [admin_users.GIFT_PATH, admin_users.UNBIND_PATH])
def test_replayed_legacy_post_cannot_mutate_either_entitlement_or_binding(surface, path):
    before = snapshot()
    for _ in range(2):
        response = surface.post(path, data={'subject': audit.subject_id(OWNER), 'days': '5',
                                         'csrf_token': 'synthetic-csrf'}, follow_redirects=False)
        assert snapshot() == before
        assert response.status_code == 409
        assert '/admin/entitlement-ops' in response.text
        assert '权益' in response.text and '预览' in response.text
        secrets_absent(response.text)
    assert not any(e['ok'] and e['action'] in ('user.gift_days', 'user.force_unbind') for e in audit.recent())


@pytest.mark.parametrize('path', [admin_users.GIFT_PATH, admin_users.UNBIND_PATH])
@pytest.mark.parametrize('gate', ['anonymous', 'ordinary_user', 'csrf', 'ip', 'unknown_subject'])
def test_legacy_migration_still_enforces_real_auth_csrf_ip_and_subject(surface, monkeypatch, path, gate):
    before = snapshot()
    body = {'subject': audit.subject_id(OWNER), 'days': '5', 'csrf_token': 'synthetic-csrf'}
    expected = 403
    if gate in ('anonymous', 'ordinary_user'):
        surface.cookies.delete('admin_auth')
        if gate == 'ordinary_user':
            assert store.create_user_session('real-device', OWNER, now=NOW, expires_at=NOW + 3600)
            surface.cookies.set(configs.user_session_cookie, user._issue_session(OWNER, pw_version=1, sid='real-device'))
        expected = 401
    elif gate == 'csrf':
        body['csrf_token'] = 'wrong-token'
    elif gate == 'ip':
        monkeypatch.setattr(admin, 'admin_ip_whitelist', ['192.0.2.1'])
    else:
        body['subject'] = 'unknown-subject'
        expected = 404
    response = surface.post(path, data=body, follow_redirects=False)
    assert response.status_code == expected, response.text
    assert snapshot() == before


def paid_request():
    eid = entitlement('pro')['entitlement_id']
    uid = store.get_user_auth(OWNER)['user_id']
    with store._connect() as conn:
        aid, generation = conn.execute('SELECT account_id,generation FROM entitlement_seats WHERE entitlement_id=?', (eid,)).fetchone()
    rid = usage_details.start(user_id=uid, entitlement_id=eid, generation_kind='research',
                             request_id='req_exact_paid', now=NOW, account_id=aid, generation=generation)
    usage_details.bind_research(rid, conversation_id='PRIVATE_CONVERSATION',
                               upstream_task_id='PRIVATE_UPSTREAM_TASK')
    with store._connect() as conn:
        assert conn.execute('SELECT conversation_id,upstream_task_id FROM usage_details WHERE request_id=?',
                            (rid,)).fetchone() == ('PRIVATE_CONVERSATION', 'PRIVATE_UPSTREAM_TASK')
    assert usage_details.finish(rid, outcome='success', now=NOW)
    return rid, uid, eid


def trial_request():
    reservation = trials.reserve('PRIVATE_TRIAL_SEED')
    assert reservation
    rid = 'req_exact_trial'
    tasks.attach_attempt(rid, email=TRIAL, seed='PRIVATE_TRIAL_SEED',
        account_id=store.get_account(TOKEN)['account_id'], reservation_id=reservation, kind='research', now=NOW)
    lease = tasks.acquire_lease(rid, owner='test', now=NOW)
    assert tasks.record_submission(rid, lease, now=NOW)
    assert tasks.observe(rid, lease, status='completed', result_body='PRIVATE_REPORT_BODY',
                         conversation_id='PRIVATE_CONVERSATION', upstream_task_id='PRIVATE_UPSTREAM_TASK', now=NOW)
    return rid, store.get_user_auth(TRIAL)['user_id'], None


@pytest.mark.parametrize('source', ['paid', 'trial'])
def test_request_lookup_resolves_exact_owner_and_paid_entitlement_without_payload(surface, source):
    rid, uid, eid = paid_request() if source == 'paid' else trial_request()
    before = snapshot()
    response = surface.get(ROOT, params={'query': rid})
    assert response.status_code == 200, response.text
    value = response.json()
    assert value['user_id'] == uid
    assert value['email'] == (OWNER if source == 'paid' else TRIAL)
    assert value['matched_request'] == {'request_id': rid, 'entitlement_id': eid, 'source': source}
    if eid:
        assert eid in [row['entitlement_id'] for row in value['entitlements']]
    secrets_absent(response.text)
    assert snapshot() == before


@pytest.mark.parametrize('query', ['req_exact', 'req_exact_%', 'req_exact_paid-extra', "req_exact_paid' OR 1=1 --"])
def test_request_lookup_never_fuzzy_matches_or_interpolates_input(surface, query):
    paid_request()
    trial_request()
    response = surface.get(ROOT, params={'query': query})
    assert response.status_code == 404, response.text
    assert OWNER not in response.text and TRIAL not in response.text
    secrets_absent(response.text)


def test_existing_exact_order_lookup_still_works_and_request_lookup_requires_admin(surface):
    rid, _, _ = paid_request()
    response = surface.get(ROOT, params={'query': 'pro-paid-order'})
    assert response.status_code == 200 and response.json()['email'] == OWNER
    secrets_absent(response.text)
    surface.cookies.delete('admin_auth')
    response = surface.get(ROOT, params={'query': rid})
    assert response.status_code == 401
    secrets_absent(response.text)
