"""TC-014 / REQ-023: durable refund projection remains once per order.

The former notification page now redirects to the public announcement board.
Exercise real refund HTTP operations, then the retained notification_context
projection for deduplication and owner isolation. Browser requests separately
prove that legacy bookmarks redirect and never expose private order history.
Only supply and payment use synthetic local fixtures.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]

HARNESS = r'''
import logging
import json
import sys
import time

logging.disable(logging.CRITICAL)
from fastapi.testclient import TestClient
from app import app
from gateway import user, notifications
from utils import configs, entitlement_store, payment, plans, store

NOW = 1800000000
time.time = lambda: NOW
CSRF = 'synthetic-refund-notification-csrf'
OPS = '/admin/api/entitlement-ops'
EMAILS = {'alice': 'refund-alice@example.test', 'bob': 'refund-bob@example.test'}
store.init_db()
for name, email in EMAILS.items():
    store.create_user_with_trial(email, password_hash='synthetic', seed='seed-'+name,
                                 status='active', trial_tier='plus', trial_total=0)
    assert store.create_user_session('device-'+name, email, now=NOW, expires_at=NOW+3600)
store.upsert_account('synthetic-plus-account', plan_type='plus', status='healthy')
assert store.set_memory_policy('synthetic-plus-account', {
    'status':'ok', 'reason':'acceptance_fixture_only',
    'settings':{'sunshine':False, 'moonshine':False}}, NOW)


def client(who=None):
    c = TestClient(app, base_url='https://chatshare.test', follow_redirects=False,
                   raise_server_exceptions=False)
    c.cookies.set(configs.user_csrf_cookie, CSRF)
    if who == 'admin':
        c.cookies.set('admin_auth', 'test-admin-password')
    elif who:
        c.cookies.set(configs.user_session_cookie,
                      user._issue_session(EMAILS[who], sid='device-'+who))
    c.fixture_email = EMAILS.get(who)
    return c

admin, alice, bob, guest = [client(name) for name in ('admin', 'alice', 'bob', None)]


def page(c, query=''):
    response = c.get('/notifications'+query)
    assert response.status_code == 303, (response.status_code, response.text[:500])
    assert response.headers['location'] == '/announcements'
    board = c.get(response.headers['location'])
    assert board.status_code == 200
    context = notifications.notification_context(c.fixture_email, now=NOW)
    groups = [group for section in context['sections'] for group in section['groups']]
    projection = {
        'refunds': [event['kind'] for group in groups for event in group['events']
                    if event['kind'].startswith('refund_')],
        'hrefs': [group['link'] for group in groups],
        'serialized': json.dumps(context),
    }
    # The new announcement board must not accidentally restore private history.
    assert not any('/orders/' in link for link in projection['hrefs'] if link in board.text)
    return board, projection


def paid(oid, who='alice'):
    email = EMAILS[who]
    price = plans.plan_detail('plus-shared-1d')['price']
    store.create_order(oid, email, 'plus-shared-1d', str(price),
                              payment_provider='mock', payment_method='mock', currency='CNY')
    assert store.get_order(oid, strict=True)['status'] == 'pending'
    provider = payment.get_provider('mock')
    receipt = payment.mock_receipt(provider, store.get_order(oid), now=NOW)
    assert store.settle_verified_payment(receipt, now=NOW)
    item = entitlement_store.list_user_entitlements(email, NOW)['entitlements'][0]
    assert entitlement_store.activate_entitlement(email, item['entitlement_id'], NOW)['status'] == 'active'
    return item['entitlement_id']


def refund(oid, who='alice'):
    response = admin.get(OPS+'/lookup', params={'query':EMAILS[who]})
    assert response.status_code == 200, response.text
    row = response.json()['entitlements'][0]
    order = store.get_order(oid, strict=True)
    body = {'action':'refund', 'entitlement_id':row['entitlement_id'], 'order_id':oid,
            'expected_version':row['version'], 'operation_id':'refund-'+oid,
            'reason':'Synthetic verified duplicate charge', 'channel':'provider',
            'amount_minor':order['amount_minor'], 'csrf_token':CSRF}
    preview = admin.post(OPS+'/preview', json=body)
    assert preview.status_code == 200, preview.text
    assert store.get_order(oid)['status'] == 'paid'
    body['confirmed'] = True
    response = admin.post(OPS+'/commit', json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['status'] == 'confirmed' and result['confirmation_source'] == 'provider'
    assert store.get_order(oid)['status'] == 'refunded'
    stored = store.list_notifications(EMAILS[who], strict=True)
    assert sum(n['dedupe_key'] == result['event_id'] for n in stored) == 1
    with store._connect() as conn:
        states = conn.execute('SELECT status FROM admin_entitlement_events WHERE event_id=? ORDER BY id',
                              (result['event_id'],)).fetchall()
    assert states == [('pending',), ('confirmed',)], 'Real local provider lifecycle must execute'
    return body, result


def legacy(oid, who='alice'):
    store.create_order(oid, EMAILS[who], 'plus-shared-1d', '2.00', status='refunded',
                              payment_provider='mock', payment_method='mock', currency='CNY')
    assert store.get_order(oid, strict=True)['status'] == 'refunded'


def only_resolved(c, count):
    response, dom = page(c)
    assert dom['refunds'] == ['refund_resolved'] * count, (
        'Each refunded order must produce one terminal notice, without pending/duplicate notices',
        dom['refunds'], count)
    return response, dom


case = sys.argv[1]
if case == 'single_refresh_replay':
    paid('one-refund')
    body, result = refund('one-refund')
    stored_before = store.list_notifications(EMAILS['alice'], strict=True)
    projected = []
    for _ in range(3):
        projected.append(page(alice)[1]['refunds'])
        replay = admin.post(OPS+'/commit', json=body)
        assert replay.status_code == 200 and replay.json() == result
        assert store.list_notifications(EMAILS['alice'], strict=True) == stored_before
    projected.append(page(client('alice'))[1]['refunds'])
    assert projected == [['refund_resolved']] * 4, (
        'Refresh, repeated commit and a new client must each project one refund', projected)
elif case == 'same_entitlement_two_orders':
    first = paid('first-refund')
    second = paid('second-refund')
    assert first == second, 'Control: both orders share one entitlement and timestamp'
    refund('first-refund')
    refund('second-refund')
    assert len(store.list_notifications(EMAILS['alice'], strict=True)) == 2
    only_resolved(alice, 2)
elif case == 'legacy_control':
    legacy('legacy-only')
    assert store.list_notifications(EMAILS['alice'], strict=True) == []
    for _ in range(2):
        _, dom = only_resolved(alice, 1)
        assert '/orders/legacy-only' in dom['hrefs']
elif case == 'modern_and_legacy':
    paid('modern-refund')
    refund('modern-refund')
    legacy('unrelated-legacy-refund')
    assert len(store.list_notifications(EMAILS['alice'], strict=True)) == 1
    only_resolved(alice, 2)
elif case == 'owner_control':
    eid = paid('alice-private-order')
    refund('alice-private-order')
    legacy('bob-private-order', who='bob')
    owner_id = store.get_user_auth(EMAILS['alice'])['user_id']
    response, dom = page(bob, '?email='+EMAILS['alice']+'&user_id='+owner_id)
    assert dom['refunds'] == ['refund_resolved']
    assert '/orders/bob-private-order' in dom['hrefs']
    assert 'alice-private-order' not in dom['serialized'] and eid not in dom['serialized']
    assert 'alice-private-order' not in response.text and eid not in response.text
    response, own = page(alice, '?email='+EMAILS['bob'])
    assert 'bob-private-order' not in own['serialized']
    assert 'bob-private-order' not in response.text
    response = guest.get('/notifications?email='+EMAILS['alice'])
    assert response.status_code in (302, 303, 401, 403)
    if response.is_redirect:
        assert '/signin' in response.headers['location']
    assert 'alice-private-order' not in response.text and eid not in response.text
else:
    raise AssertionError('Unknown case: '+case)
print('REFUND_PROJECTION_OK')
'''


@pytest.mark.parametrize('case', [
    'single_refresh_replay', 'same_entitlement_two_orders', 'legacy_control',
    'modern_and_legacy', 'owner_control',
])
def test_refund_notifications_are_once_per_order_and_owner_scoped(tmp_path, case):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'version.txt').write_text('refund-notification-acceptance\n')
    (tmp_path / 'templates').symlink_to(ROOT / 'templates', target_is_directory=True)
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'TMPDIR') if key in os.environ}
    env.update(PYTHONPATH=str(ROOT), PYTHON_DOTENV_DISABLED='1', ENABLE_GATEWAY='true',
               APP_ENV='test', PAYMENT_PROVIDER='mock', ENABLE_ANTIBAN='false',
               ENABLE_SESSION_STICKY='false', SCHEDULED_REFRESH='false', API_PREFIX='',
               ADMIN_PASSWORD='test-admin-password',
               USER_SESSION_SECRET='synthetic-refund-notification-session-key',
               FLEET_MAX_SHARED_SEEDS_PER_ACCOUNT='3',
               FLEET_DB_PATH=str(tmp_path / 'fleet.db'),
               SESSION_DB_PATH=str(tmp_path / 'sessions.db'),
               AUDIT_DB_PATH=str(tmp_path / 'audit.db'))
    result = subprocess.run([sys.executable, '-c', HARNESS, case], cwd=tmp_path,
                            env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout[-1000:] + result.stderr[-3000:]
    assert 'REFUND_PROJECTION_OK' in result.stdout
