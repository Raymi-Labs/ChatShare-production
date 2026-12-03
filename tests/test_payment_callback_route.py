"""支付回调入口（``gateway.saas.api_payment_callback``）：验签只是入场券，不是放行。

``tests/test_payment_provider_contract.py`` 固定的是 ``payment.validate_callback`` 这一层
的裁决；``tests/test_real_payment_providers.py`` 固定的是 provider 自己的 ``verify``。
本文件补的是**中间那一层**：真实的 HTTP 回调入口。它才是支付网关实际打到的地方，
也是最容易出「验签过了就直接结算」这类缺口的地方 —— 而此前这层没有任何测试。

覆盖：
  1. 签名校验：易支付 MD5 与 Stripe 原始报文验签，篡改 / 过期 / 错商户号一律拒绝；
  2. 重放防护：同一渠道流水号不能激活第二张单，同一张单的重复投递保持幂等；
  3. 拒绝路径的状态码语义：终局不符回 400（重投无意义），订单尚未可见回 500（应重投）；
  4. 未配置 / mock 渠道在入口就被挡住，回调永远不产生结算。
"""

import hashlib
import hmac
import json
import time

import pytest
from test_memory_fixture_support import prepared_memory_off
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway import saas
from utils import audit, configs, payment, store
from utils.payment_providers import EpayProvider

EPAY_KEY = 'epay-merchant-secret'
STRIPE_WEBHOOK_SECRET = 'whsec_example'

EPAY_NOTIFY = '/api/payment/epay/notify'
STRIPE_WEBHOOK = '/api/payment/stripe/webhook'
GENERIC_CALLBACK = '/api/payment/callback'


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    """两个真实渠道都配置完整；mock 在测试环境外不可达（见 test_payment_guard）。"""
    for key, value in {'app_env': 'test', 'payment_provider': 'epay,stripe', 'payment_currency': 'CNY',
                       'payment_public_url': 'https://shop.example', 'epay_url': 'https://pay.example',
                       'epay_pid': '123', 'epay_key': EPAY_KEY, 'epay_methods': ['alipay', 'wxpay'],
                       'stripe_secret_key': 'sk_test_example',
                       'stripe_webhook_secret': STRIPE_WEBHOOK_SECRET}.items():
        monkeypatch.setattr(configs, key, value)


@pytest.fixture
def client(db, monkeypatch):
    """把真实 handler 挂到三个生产路径上，由 ``request.url.path`` 自己分发。

    刻意不重新实现任何逻辑：测的就是 ``gateway.saas`` 里那份会在生产运行的代码。
    """
    isolate_audit_db(monkeypatch)
    api = FastAPI()
    api.add_api_route(EPAY_NOTIFY, saas.api_payment_callback, methods=['GET', 'POST'])
    api.add_api_route(STRIPE_WEBHOOK, saas.api_payment_callback, methods=['POST'])
    api.add_api_route(GENERIC_CALLBACK, saas.api_payment_callback, methods=['POST'])
    with TestClient(api) as test_client:
        yield test_client


def isolate_audit_db(monkeypatch):
    """审计落到 per-test 文件：断言「拒绝了什么」时不会被别的用例的记录串台。"""
    import tempfile
    from pathlib import Path
    path = Path(tempfile.mkdtemp(prefix='payment-callback-audit-')) / 'audit.db'
    monkeypatch.setattr(configs, 'audit_db_path', str(path))
    monkeypatch.setattr(audit, '_initialized_paths', set())


def events(action):
    return [e for e in audit.recent() if e['action'] == action]


# --------------------------------------------------------------------- 夹具

def pending_order(order_id='ord_test', *, amount='99', provider='epay', method='alipay',
                  status='pending', email='buyer@example.com'):
    store.create_order(order_id, email, 'plus-solo-1m', amount, status=status,
                       payment_provider=provider, payment_method=method, currency='CNY')
    return store.get_order(order_id, strict=True)


def epay_params(**changes):
    """一份**签名有效**的回调报文：先按调用方给的值签名，再带上签名。"""
    values = {'pid': '123', 'out_trade_no': 'ord_test', 'trade_no': 'txn_test',
              'type': 'alipay', 'trade_status': 'TRADE_SUCCESS', 'money': '99.00',
              'sign_type': 'MD5'}
    values.update(changes)
    values['sign'] = EpayProvider().sign(values)
    return values


def epay_params_then_tampered(field, value):
    """先对**诚实**报文签名，再改动其中一个字段 —— 这才是篡改的真实形状。"""
    params = epay_params()
    params[field] = value
    return params


def stripe_event(**session_changes):
    session = {'mode': 'payment', 'payment_status': 'paid', 'client_reference_id': 'ord_test',
               'payment_intent': 'pi_test', 'amount_total': 9900, 'currency': 'cny'}
    session.update(session_changes)
    raw = json.dumps({'type': 'checkout.session.completed',
                      'data': {'object': session}}).encode()
    return raw, stripe_signature(raw)


def stripe_signature(raw, timestamp=None):
    timestamp = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(STRIPE_WEBHOOK_SECRET.encode(), str(timestamp).encode() + b'.' + raw,
                      hashlib.sha256).hexdigest()
    return f't={timestamp},v1={digest}'


# ------------------------------------------------------------- 易支付：签名校验

def test_epay_notify_with_a_valid_signature_settles_the_order(client):
    order = pending_order()

    response = client.get(EPAY_NOTIFY, params=epay_params())

    assert response.status_code == 200 and response.text == 'success'
    fresh = store.get_order(order['order_id'], strict=True)
    assert fresh['status'] == 'paid'
    # 渠道流水号被记下：退款要靠它回到渠道侧定位单据
    assert payment.settled_transaction(order['order_id']) == ('epay', 'txn_test')
    settled = events('payment.settled')
    assert len(settled) == 1 and settled[0]['detail']['source'] == 'provider_callback'


def test_epay_notify_accepts_a_form_post(client):
    pending_order()

    response = client.post(EPAY_NOTIFY, data=epay_params())

    assert response.status_code == 200 and response.text == 'success'
    assert store.get_order('ord_test', strict=True)['status'] == 'paid'


@pytest.mark.parametrize('field,value', [
    ('money', '0.01'),       # 把金额改小
    ('money', '9900.00'),    # 把金额改大
    ('trade_no', 'txn_other'),
    ('out_trade_no', 'ord_other'),
    ('trade_status', 'TRADE_FINISHED'),
])
def test_epay_notify_rejects_a_payload_tampered_after_signing(client, field, value):
    """签名必须覆盖整份报文：任何一处事后改动都让整条回调作废，订单纹丝不动。"""
    order = pending_order()

    response = client.get(EPAY_NOTIFY, params=epay_params_then_tampered(field, value))

    assert response.status_code == 400 and response.text == 'fail'
    assert store.get_order(order['order_id'], strict=True)['status'] == 'pending'
    assert payment.settled_transaction(order['order_id']) is None
    assert events('payment.settled') == []
    assert [e['detail']['reason'] for e in events('payment.callback_rejected')] == ['invalid_callback']


@pytest.mark.parametrize('changes', [
    {'pid': '999'},                      # 别人的商户号
    {'trade_status': 'WAIT_BUYER_PAY'},  # 签得对，但不是付款成功
    {'trade_status': 'TRADE_CLOSED'},
    {'type': 'bank'},                    # 未开通的支付方式
])
def test_epay_notify_rejects_a_well_signed_callback_that_proves_nothing(client, changes):
    """签名有效只说明「是谁发的」；商户号 / 交易状态 / 支付方式仍要逐条认。"""
    order = pending_order()

    response = client.get(EPAY_NOTIFY, params=epay_params(**changes))

    assert response.status_code == 400 and response.text == 'fail'
    assert store.get_order(order['order_id'], strict=True)['status'] == 'pending'
    assert payment.settled_transaction(order['order_id']) is None
    assert [e['detail']['reason'] for e in events('payment.callback_rejected')] == ['invalid_callback']


def test_epay_notify_rejects_a_signature_that_does_not_cover_every_field(client):
    """签名只覆盖部分参数等于没有签名：多带一个未签名的字段也必须被拒。"""
    pending_order()
    params = epay_params()
    params['extra'] = '1'  # 未参与签名

    response = client.get(EPAY_NOTIFY, params=params)

    assert response.status_code == 400


def test_epay_notify_rejects_duplicated_query_parameters(client):
    """同名参数出现两次：取哪一个是实现细节，不猜 —— 直接拒绝。"""
    pending_order()
    params = epay_params()
    query = '&'.join(f'{k}={v}' for k, v in params.items()) + '&pid=123'

    response = client.get(EPAY_NOTIFY + '?' + query)

    assert response.status_code == 400 and response.text == 'fail'
    assert store.get_order('ord_test', strict=True)['status'] == 'pending'


def test_epay_notify_response_never_echoes_the_merchant_secret(client):
    pending_order()

    response = client.get(EPAY_NOTIFY, params=epay_params())

    assert EPAY_KEY not in response.text


# ------------------------------------------------------------- 易支付：重放防护

def test_one_channel_transaction_cannot_settle_a_second_order(client):
    """同一个支付流水号被拿去激活另一张单 —— 重放，第二张必须保持 pending。"""
    first = pending_order('ord_first')
    second = pending_order('ord_second')

    accepted = client.get(EPAY_NOTIFY, params=epay_params(out_trade_no=first['order_id']))
    assert accepted.status_code == 200 and accepted.text == 'success'

    replayed = client.get(EPAY_NOTIFY, params=epay_params(out_trade_no=second['order_id']))

    assert replayed.status_code == 400 and replayed.text == 'fail'
    assert store.get_order(second['order_id'], strict=True)['status'] == 'pending'
    assert payment.settled_transaction(second['order_id']) is None
    assert 'transaction_replay' in [e['detail']['reason'] for e in events('payment.callback_rejected')]


def test_whitespace_variants_of_a_transaction_id_are_the_same_transaction(client):
    """渠道对同一笔支付上报 ``" txn_test "`` 时，不能绕开上一次的绑定。"""
    first = pending_order('ord_first')
    second = pending_order('ord_second')
    client.get(EPAY_NOTIFY, params=epay_params(out_trade_no=first['order_id']))

    response = client.get(EPAY_NOTIFY,
                          params=epay_params(out_trade_no=second['order_id'], trade_no=' txn_test '))

    assert response.status_code == 400
    assert store.get_order(second['order_id'], strict=True)['status'] == 'pending'


def test_duplicate_delivery_is_idempotent_and_does_not_extend_the_subscription(client):
    """支付网关必然重投：重复通知必须成功返回，且不重复延长有效期。"""
    order = pending_order()

    first = client.get(EPAY_NOTIFY, params=epay_params())
    expiry = store.get_order(order['order_id'], strict=True)['expires_at']
    for _ in range(3):
        repeat = client.get(EPAY_NOTIFY, params=epay_params())
        assert repeat.status_code == 200 and repeat.text == 'success'
        assert store.get_order(order['order_id'], strict=True)['expires_at'] == expiry

    assert first.status_code == 200
    assert len(events('payment.settled')) == 1  # 只记一次真实收款


def test_a_closed_order_cannot_be_reactivated_by_a_late_callback(client):
    """已作废的单不再接受支付事实 —— 否则「作废」就成了摆设。"""
    order = pending_order('ord_closed', status='expired')

    response = client.get(EPAY_NOTIFY, params=epay_params(out_trade_no=order['order_id']))

    assert response.status_code == 400
    assert store.get_order(order['order_id'], strict=True)['status'] == 'expired'


# ----------------------------------------------------- 易支付：拒绝路径的状态码

def test_amount_mismatch_is_a_terminal_rejection(client):
    """少付 / 多付都不会重投出正确结果，因此是 400 而不是 500。"""
    order = pending_order(amount='99')

    response = client.get(EPAY_NOTIFY, params=epay_params(money='98.00'))

    assert response.status_code == 400 and response.text == 'fail'
    assert store.get_order(order['order_id'], strict=True)['status'] == 'pending'
    assert [e['detail']['reason'] for e in events('payment.callback_rejected')] == ['amount_mismatch']


def test_an_order_not_yet_visible_asks_the_gateway_to_retry(client):
    """订单还没落库（跨进程可见性）是唯一值得重投的失败 —— 必须回 500。"""
    response = client.get(EPAY_NOTIFY, params=epay_params(out_trade_no='ord_missing'))

    assert response.status_code == 500
    assert [e['detail']['reason'] for e in events('payment.callback_rejected')] == ['unknown_order']


def test_callback_is_unavailable_when_the_channel_credentials_are_gone(client, monkeypatch):
    """凭据被摘掉后连验签都做不了 —— 503，且拒绝发生在任何状态流转之前。"""
    monkeypatch.setattr(configs, 'epay_key', '')

    response = client.get(EPAY_NOTIFY, params=epay_params())

    assert response.status_code == 503
    assert store.get_meta('paytxn:epay:txn_test') is None


def test_turning_the_channel_off_does_not_strand_existing_orders(client, monkeypatch):
    """关掉渠道开关只停止新下单：凭据仍在时，已创建订单继续收得到付款通知。

    这是 docs/payments.md 明确承诺的行为（换商户 / 摘密钥前要先处理未完成订单），
    也是 ``get_provider(..., for_callback=True)`` 存在的理由 —— 开关一关就让在途订单
    收不到钱，等于把用户的付款变成无主资金。
    """
    monkeypatch.setattr(configs, 'payment_provider', '')
    order = pending_order()

    response = client.get(EPAY_NOTIFY, params=epay_params())

    assert response.status_code == 200 and response.text == 'success'
    assert store.get_order(order['order_id'], strict=True)['status'] == 'paid'


def test_mock_channel_is_refused_at_the_callback_entry(client, monkeypatch):
    """mock 没有可校验的签名 —— 这个入口对它必须完全关闭。

    否则任何注册用户「建单 + 自投回调」两步就能把自己的单置成已支付。
    """
    monkeypatch.setattr(configs, 'payment_provider', 'mock')
    pending_order(provider='mock', method='')

    response = client.post(GENERIC_CALLBACK, json={'order_id': 'ord_test', 'trade_no': 'txn'})

    assert response.status_code == 403
    assert store.get_order('ord_test', strict=True)['status'] == 'pending'


# ------------------------------------------------------------------ Stripe

def test_stripe_webhook_verifies_the_raw_body_and_settles(client):
    order = pending_order(provider='stripe', method='stripe')
    raw, signature = stripe_event()

    response = client.post(STRIPE_WEBHOOK, content=raw,
                           headers={'stripe-signature': signature})

    assert response.status_code == 200 and response.json()['ok'] is True
    assert store.get_order(order['order_id'], strict=True)['status'] == 'paid'


@pytest.mark.parametrize('case', ['tampered_body', 'stale_timestamp', 'absent_signature'])
def test_stripe_webhook_rejects_anything_it_cannot_attribute(client, case):
    order = pending_order(provider='stripe', method='stripe')
    raw, signature = stripe_event()
    if case == 'tampered_body':
        body, header = raw + b' ', signature          # 签名覆盖原始报文，改一个字节即失效
    elif case == 'stale_timestamp':
        body, header = raw, stripe_signature(raw, int(time.time()) - 600)
    else:
        body, header = raw, ''

    response = client.post(STRIPE_WEBHOOK, content=body, headers={'stripe-signature': header})

    assert response.status_code == 400
    assert store.get_order(order['order_id'], strict=True)['status'] == 'pending'


def test_stripe_webhook_ignores_events_that_are_not_a_completed_payment(client):
    """未付款的 completed 与其它事件类型都不是付款事实 —— 200 但不结算。"""
    order = pending_order(provider='stripe', method='stripe')
    raw, signature = stripe_event(payment_status='unpaid')

    response = client.post(STRIPE_WEBHOOK, content=raw,
                           headers={'stripe-signature': signature})

    assert response.status_code == 200 and response.json() == {'ok': True}
    assert store.get_order(order['order_id'], strict=True)['status'] == 'pending'
    assert events('payment.settled') == []


def test_stripe_webhook_rejects_an_amount_that_does_not_match_the_order(client):
    order = pending_order(provider='stripe', method='stripe', amount='99')
    raw, signature = stripe_event(amount_total=100)

    response = client.post(STRIPE_WEBHOOK, content=raw,
                           headers={'stripe-signature': signature})

    assert response.status_code == 400
    assert store.get_order(order['order_id'], strict=True)['status'] == 'pending'
    assert [e['detail']['reason'] for e in events('payment.callback_rejected')] == ['amount_mismatch']


def test_stripe_duplicate_delivery_does_not_extend_the_subscription(client):
    order = pending_order(provider='stripe', method='stripe')
    raw, signature = stripe_event()

    for _ in range(3):
        response = client.post(STRIPE_WEBHOOK, content=raw,
                               headers={'stripe-signature': signature})
        assert response.status_code == 200

    assert store.get_order(order['order_id'], strict=True)['status'] == 'paid'
    assert len(events('payment.settled')) == 1


def test_late_valid_callback_records_money_without_guessing_time_or_losing_transaction(client, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    store.upsert_account('late-callback-account', plan_type='plus', status='healthy')
    prepared_memory_off('late-callback-account')
    for name in ('buyer', 'other'):
        store.create_user_with_trial(name + '@example.com', password_hash='synthetic',
                                     seed=name, status='active', trial_tier='plus', trial_total=0)
    store.create_order('ord_test', 'buyer@example.com', 'plus-solo-1m', '99',
                       payment_provider='epay', payment_method='alipay', currency='CNY', reserve_capacity=True)
    monkeypatch.setattr(time, 'time', lambda: now + configs.order_pending_ttl)
    store.create_order('new-seat-holder', 'other@example.com', 'plus-solo-1m', '99', reserve_capacity=True)
    response = client.get(EPAY_NOTIFY, params=epay_params())
    assert response.status_code == 200 and response.text == 'success'
    order = store.get_order('ord_test')
    assert order['status'] == 'paid' and order['expires_at'] is None
    assert order['activation_status'] == 'pending_time_verification'
    receipt = store.get_payment_receipt('epay', 'txn_test')
    assert receipt['paid_at'] is None and receipt['payment_status'] == 'pending_time_verification'
    assert payment.settled_transaction('ord_test') == ('epay', 'txn_test')
    assert len(events('payment.settled')) == 1
    store.expire_order('new-seat-holder')
    response = client.get(EPAY_NOTIFY, params=epay_params())
    assert response.status_code == 200 and response.text == 'success'
    expiry = store.get_order('ord_test')['expires_at']
    assert expiry is None, 'freed capacity cannot invent a missing channel payment time'
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0
    assert client.get(EPAY_NOTIFY, params=epay_params()).text == 'success'
    assert store.get_order('ord_test')['expires_at'] == expiry
    assert len(events('payment.settled')) == 1
