"""后台支付配置通过真实 HTTP、真实 SQLite 验证，不依赖外部商户。"""
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi.middleware.cors import CORSMiddleware
from utils.admin_browser_boundary import PaymentSettingsBrowserBoundary
from fastapi.templating import Jinja2Templates

from gateway import admin, admin_payments
from utils import configs, payment, payment_settings, store


@pytest.fixture
def client(db, monkeypatch):
    for key, value in {'payment_provider': '', 'payment_currency': 'CNY',
                       'payment_public_url': '', 'epay_url': '', 'epay_pid': '', 'epay_key': '',
                       'epay_methods': ['alipay', 'wxpay'], 'stripe_secret_key': '',
                       'stripe_webhook_secret': ''}.items():
        monkeypatch.setattr(configs, key, value)
    monkeypatch.setattr(admin, 'admin_password', 'test-payment-admin')
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    admin.rate_limit_buckets.clear()
    import app
    monkeypatch.setattr(app, 'templates', Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / 'templates')))
    api = FastAPI()
    api.add_middleware(CORSMiddleware, allow_origins=['*'], allow_credentials=True,
                       allow_methods=['*'], allow_headers=['*'])
    api.add_middleware(PaymentSettingsBrowserBoundary, api_prefix='example')
    @api.get('/public-api')
    async def public_api():
        return {'ok': True}
    for prefix in ('', '/example'):
        api.add_api_route(prefix + '/admin/payments', admin_payments.page, methods=['GET'])
        api.add_api_route(prefix + '/admin/payments/data', admin_payments.data, methods=['GET'])
        api.add_api_route(prefix + '/admin/payments/save', admin_payments.save, methods=['POST'])
    with TestClient(api) as client:
        client.cookies.set(admin.ADMIN_COOKIE_NAME, 'test-payment-admin')
        yield client


def payload(data):
    return {'revision': data['revision'], 'payment_provider': 'epay,stripe', 'payment_currency': 'CNY',
            'payment_public_url': 'https://shop.example', 'epay_url': 'https://pay.example',
            'epay_pid': '123', 'epay_key': 'private-epay-secret', 'epay_methods': ['alipay', 'wxpay'],
            'stripe_secret_key': 'sk_test_private', 'stripe_webhook_secret': 'whsec_private'}


def submit(client, body, data):
    return client.post('/admin/payments/save', json=body, headers={'x-payment-csrf': data['csrf_token']})


def test_save_is_redacted_persistent_and_live(client, monkeypatch):
    initial = client.get('/admin/payments/data').json()
    assert initial['source'] == 'environment'
    body = payload(initial)
    result = submit(client, body, initial)
    assert result.status_code == 200
    for key in payment_settings.SECRETS:
        assert body[key] not in result.text
        assert key not in result.json()
    assert result.headers['cache-control'] == 'no-store'
    assert [m['value'] for m in payment.payment_methods()] == ['alipay', 'wxpay', 'stripe']
    # 新对象和重新初始化数据库仍使用保存值，不依赖进程 globals 修改。
    monkeypatch.setattr(store, '_INITIALIZED', False)
    monkeypatch.setattr(configs, 'epay_key', 'new-env-value')
    assert payment.get_provider('epay').settings['epay_key'] == 'private-epay-secret'
    assert client.get('/admin/payments/data').json()['source'] == 'database'


def test_empty_secret_preserves_and_explicit_clear_requires_disabled_channel(client):
    initial = client.get('/admin/payments/data').json()
    saved = submit(client, payload(initial), initial).json()
    assert submit(client, {'revision': saved['revision'], 'epay_key': ''}, saved).status_code == 200
    saved = client.get('/admin/payments/data').json()
    assert payment_settings.current()['epay_key'] == 'private-epay-secret'
    assert submit(client, {'revision': saved['revision'], 'clear_secrets': ['epay_key']}, saved).status_code == 400
    result = submit(client, {'revision': saved['revision'], 'payment_provider': 'stripe', 'clear_secrets': ['epay_key']}, saved)
    assert result.status_code == 200
    assert result.json()['secrets_configured']['epay_key'] is False


def test_disabling_stops_checkout_but_retains_pending_callback_provider(client):
    initial = client.get('/admin/payments/data').json()
    saved = submit(client, payload(initial), initial).json()
    assert submit(client, {'revision': saved['revision'], 'payment_provider': ''}, saved).status_code == 200
    assert payment.get_provider('epay') is None
    assert payment.get_provider('epay', for_callback=True).configured()


def test_stale_edit_cannot_overwrite_new_configuration(client):
    initial = client.get('/admin/payments/data').json()
    assert submit(client, payload(initial), initial).status_code == 200
    assert submit(client, payload(initial), initial).status_code == 409


@pytest.mark.parametrize('change', [
    {'payment_public_url': 'http://shop.example'}, {'payment_provider': 'mock'},
    {'stripe_secret_key': 'bad-key'}, {'payment_currency': 'USD'}, {'epay_methods': []},
    {'epay_url': 'https://user:password@pay.example'}, {'payment_provider': ['stripe']},
    {'unknown': 'value'}, {'clear_secrets': ['private']},
])
def test_invalid_config_does_not_write(client, change):
    initial = client.get('/admin/payments/data').json()
    assert submit(client, {**payload(initial), **change}, initial).status_code == 400
    assert store.get_meta(payment_settings.KEY, strict=True) is None


def test_auth_csrf_origin_and_prefix(client):
    assert client.get('/example/admin/payments/data').status_code == 200
    assert client.get('/admin/payments').status_code == 200
    data = client.get('/admin/payments/data').json()
    assert client.post('/admin/payments/save', json=payload(data)).status_code == 403
    # 外站脚本不能读取响应取得 CSRF；带自定义头的写入不能通过预检。
    response = client.get('/admin/payments/data', headers={'Origin': 'https://attacker.example'})
    assert 'access-control-allow-origin' not in response.headers
    assert client.options('/admin/payments/save', headers={
        'Origin': 'https://attacker.example', 'Access-Control-Request-Method': 'POST',
        'Access-Control-Request-Headers': 'content-type,x-payment-csrf'}).status_code == 403
    client.cookies.clear()
    assert client.get('/admin/payments/data').status_code == 401
    assert submit(client, payload(data), data).status_code == 401
    assert client.get('/admin/payments', follow_redirects=False).status_code == 302


def test_store_failure_is_not_reported_as_success(client, monkeypatch):
    data = client.get('/admin/payments/data').json()
    def fail(*args, **kwargs):
        raise store.StoreError('synthetic secret must not escape')
    monkeypatch.setattr(store, 'compare_and_set_meta', fail)
    result = submit(client, payload(data), data)
    assert result.status_code == 503 and 'synthetic secret' not in result.text
    assert payment_settings.current()['payment_provider'] == ''
    monkeypatch.setattr(store, 'get_meta', fail)
    assert client.get('/admin/payments/data').status_code == 503
    assert payment.get_provider() is None


def test_secret_and_audit_do_not_escape_page_or_responses(client, monkeypatch):
    from utils import audit
    events = []
    monkeypatch.setattr(audit, 'record', lambda *a, **kw: events.append(kw))
    data = client.get('/admin/payments/data').json()
    submit(client, payload(data), data)
    text = client.get('/admin/payments').text + client.get('/admin/payments/data').text + json.dumps(events)
    assert all(secret not in text for secret in ('private-epay-secret', 'sk_test_private', 'whsec_private'))


def test_concurrent_saves_have_one_winner(client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    initial = payment_settings.public()
    barrier = Barrier(2)
    def attempt(pid):
        body = {**payload(initial), 'epay_pid': pid}
        barrier.wait()
        try:
            payment_settings.save(body)
            return 'saved'
        except payment_settings.SettingsConflict:
            return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, ['123', '456'])) == ['conflict', 'saved']
    assert payment_settings.current()['epay_pid'] in ('123', '456')


def test_corrupt_storage_does_not_fall_back_to_environment(client, monkeypatch):
    monkeypatch.setattr(configs, 'payment_provider', 'stripe')
    store.set_meta(payment_settings.KEY, '{broken')
    assert client.get('/admin/payments/data').status_code == 503
    assert payment.get_provider('stripe') is None


@pytest.mark.parametrize('origin', ['https://chatshare.tv', 'https://mirror.example:8443'])
def test_proxy_host_and_scheme_do_not_block_authenticated_save(client, origin):
    headers = {'Origin': origin, 'Host': 'internal-backend:5005'}
    data = client.get('/admin/payments/data', headers=headers).json()
    result = client.post('/admin/payments/save', headers={**headers, 'x-payment-csrf': data['csrf_token']},
                         json=payload(data))
    assert result.status_code == 200
    assert payment_settings.current()['payment_provider'] == 'epay,stripe'
    assert 'access-control-allow-origin' not in result.headers


@pytest.mark.parametrize('prefix', ['', '/example'])
def test_browser_boundary_protects_all_payment_responses(client, prefix):
    origin = {'Origin': 'https://attacker.example'}
    for path in ('', '/data', '/missing'):
        response = client.get(prefix + '/admin/payments' + path, headers=origin)
        assert not any(k.startswith('access-control-') for k in response.headers)
        assert response.headers['cache-control'] == 'no-store'
        assert response.headers['x-frame-options'] == 'DENY'
        assert response.headers['x-content-type-options'] == 'nosniff'
    response = client.post(prefix + '/admin/payments/save', data={'payment_provider': 'epay'}, headers=origin)
    assert response.status_code == 403
    assert 'access-control-allow-origin' not in response.headers
    response = client.get('/public-api', headers=origin)
    assert response.headers['access-control-allow-origin'] == origin['Origin']


def test_wrong_or_expired_csrf_is_rejected_behind_proxy(client, monkeypatch):
    data = client.get('/admin/payments/data').json()
    for token in ('forged', admin_payments._csrf('another-admin')):
        assert client.post('/admin/payments/save', json=payload(data), headers={
            'Origin': 'https://chatshare.tv', 'x-payment-csrf': token}).status_code == 403
    import time
    now = time.time()
    monkeypatch.setattr(admin_payments.time, 'time', lambda: now + 3601)
    assert submit(client, payload(data), data).status_code == 403


@pytest.mark.parametrize('prefix', [None, ''])
def test_browser_boundary_supports_unconfigured_prefix(prefix):
    api = FastAPI()
    api.add_middleware(CORSMiddleware, allow_origins=['*'], allow_credentials=True)
    api.add_middleware(PaymentSettingsBrowserBoundary, api_prefix=prefix)
    @api.get('/admin/payments')
    async def test_page():
        return {'ok': True}
    with TestClient(api) as client:
        response = client.get('/admin/payments', headers={'Origin': 'https://other.example'})
        assert response.status_code == 200
        assert 'access-control-allow-origin' not in response.headers
