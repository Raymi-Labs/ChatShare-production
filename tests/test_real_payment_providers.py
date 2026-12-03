"""真实渠道：签名、金额、跨渠道/方式隔离及 Stripe 下单幂等。"""
import hashlib
import hmac
import json
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
import stripe

from utils import configs, payment, store
from utils.payment_providers import EpayProvider, StripeProvider


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    for key, value in {'payment_provider': 'epay,stripe', 'payment_currency': 'CNY',
                       'payment_public_url': 'https://shop.example', 'epay_url': 'https://pay.example',
                       'epay_pid': '123', 'epay_key': 'test-secret', 'epay_methods': ['alipay', 'wxpay'],
                       'stripe_secret_key': 'sk_test_example', 'stripe_webhook_secret': 'whsec_example'}.items():
        monkeypatch.setattr(configs, key, value)


def epay_payload(**changes):
    values = {'pid': '123', 'out_trade_no': 'ord_test', 'trade_no': 'txn_test',
              'type': 'alipay', 'trade_status': 'TRADE_SUCCESS', 'money': '99.00'}
    values.update(changes)
    values['sign'] = EpayProvider().sign(values)
    return values


def stripe_payload(**changes):
    session = {'mode': 'payment', 'payment_status': 'paid', 'client_reference_id': 'ord_test',
               'payment_intent': 'pi_test', 'amount_total': 9900, 'currency': 'cny'}
    session.update(changes)
    raw = json.dumps({'type': 'checkout.session.completed', 'data': {'object': session}}).encode()
    return signed(raw)


def signed(raw, timestamp=None):
    timestamp = timestamp or int(time.time())
    signature = hmac.new(b'whsec_example', str(timestamp).encode() + b'.' + raw, hashlib.sha256).hexdigest()
    return {'raw_body': raw, 'signature': f't={timestamp},v1={signature}'}


def test_available_methods_and_incomplete_configuration(monkeypatch):
    assert [m['value'] for m in payment.payment_methods()] == ['alipay', 'wxpay', 'stripe']
    monkeypatch.setattr(configs, 'epay_key', '')
    assert payment.get_provider('epay') is None
    assert [m['value'] for m in payment.payment_methods()] == ['stripe']
    monkeypatch.setattr(configs, 'payment_currency', 'USD')
    assert payment.payment_methods() == []


def test_epay_sign_known_vector():
    assert EpayProvider().sign({'b': '2', 'a': '1', 'empty': '', 'sign_type': 'MD5'}) == hashlib.md5(b'a=1&b=2test-secret').hexdigest()


def test_epay_return_targets_order_result():
    from urllib.parse import parse_qs, urlsplit
    result = EpayProvider().begin({'order_id': 'ord_return', 'tier_id': 'plus-solo-1m',
                                  'amount': '99.00', 'payment_method': 'alipay'})
    params = parse_qs(urlsplit(result['redirect_url']).query)
    assert params['return_url'] == ['https://shop.example/payment/result?order_id=ord_return']


def test_epay_verify_tampering_and_identity():
    provider = EpayProvider()
    assert provider.verify(epay_payload()).amount == '99.00'
    tampered = epay_payload()
    tampered['money'] = '1.00'
    assert provider.verify(tampered) is None
    assert provider.verify(epay_payload(pid='wrong')) is None
    assert provider.verify(epay_payload(trade_status='WAIT_BUYER_PAY')) is None
    assert provider.verify({'money': []}) is None


def test_stripe_raw_signature_and_replay_window():
    provider = StripeProvider()
    payload = stripe_payload()
    assert provider.verify(payload).amount == '99.00'
    assert provider.verify({**payload, 'raw_body': payload['raw_body'] + b' '}) is None
    assert provider.verify(signed(payload['raw_body'], int(time.time()) - 600)) is None
    assert provider.verify(stripe_payload(currency='usd')) is None
    with pytest.raises(payment.PaymentError, match='等待'):
        provider.verify(stripe_payload(payment_status='unpaid'))


def test_order_snapshot_and_duplicate_callback(db):
    store.create_order('ord_test', 'buyer@example.com', 'plus-solo-1m', '99',
                       payment_provider='epay', payment_method='alipay', currency='CNY')
    provider = EpayProvider()
    callback = provider.verify(epay_payload())
    assert payment.validate_callback(provider, callback)['currency'] == 'CNY'
    assert payment.validate_callback(provider, callback)['order_id'] == 'ord_test'
    for candidate in (provider.verify(epay_payload(money='1')), provider.verify(epay_payload(type='wxpay')),
                      StripeProvider().verify(stripe_payload())):
        with pytest.raises(payment.PaymentError):
            payment.validate_callback(provider, candidate)


def test_stripe_checkout_uses_server_amount_and_idempotency(monkeypatch):
    seen = {}
    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(url='https://checkout.stripe.com/c/pay/test')
    import stripe
    monkeypatch.setattr(stripe, 'StripeClient', lambda *a, **kw: SimpleNamespace(
        v1=SimpleNamespace(checkout=SimpleNamespace(sessions=SimpleNamespace(create=create)))))
    order = {'order_id': 'ord_test', 'amount': '99.00', 'tier_id': 'plus-solo-1m', 'email': 'buyer@example.com'}
    assert StripeProvider().begin(order)['redirect_url'].startswith('https://checkout.stripe.com/')
    assert seen['params']['line_items'][0]['price_data']['unit_amount'] == 9900
    assert seen['params']['adaptive_pricing'] == {'enabled': False}
    assert seen['options']['idempotency_key'] == 'checkout-ord_test'
    assert seen['params']['success_url'].startswith('https://shop.example/payment/result?order_id=')


def test_legacy_database_migration_preserves_orders(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE orders (order_id TEXT PRIMARY KEY, email TEXT, tier_id TEXT, amount TEXT, status TEXT, expires_at INTEGER, created_at INTEGER, updated_at INTEGER)')
        conn.execute("INSERT INTO orders VALUES ('old', 'buyer@example.com', 'plus-solo-1m', '99', 'paid', 2000000000, 1, 1)")
    monkeypatch.setattr(store, '_DB_PATH', str(path))
    monkeypatch.setattr(store, '_INITIALIZED', False)
    store.init_db()
    order = store.get_order('old', strict=True)
    assert order['status'] == 'paid' and order['expires_at'] == 2000000000
    assert order['payment_provider'] is None and order['currency'] is None


def test_malformed_signature_and_url_fail_closed(monkeypatch):
    assert EpayProvider().verify({**epay_payload(), 'sign': '非法签名'}) is None
    monkeypatch.setattr(configs, 'epay_url', 'https://[')
    assert payment.get_provider('epay') is None


# ---------------------------------------------------------- 主动查询（对账兜底）

def _epay_query_stub(monkeypatch, body=None, error=None):
    """替换 HTTP 层，断言的是「渠道回包怎么被解释」，不是「请求怎么发」。"""
    from utils import payment_providers
    seen = {}

    def _get(url, params):
        seen['url'] = url
        seen['params'] = params
        if error:
            raise error
        return body
    monkeypatch.setattr(payment_providers, '_http_get_json', _get)
    return seen


def _epay_order(order_id='ord_test', amount='99.00', method='alipay'):
    return {'order_id': order_id, 'amount': amount, 'payment_method': method,
            'tier_id': 'plus-solo-1m'}


def test_epay_query_reads_the_order_status(monkeypatch):
    _epay_query_stub(monkeypatch, {'code': 1, 'msg': 'ok', 'status': 1, 'trade_no': 't-1',
                                   'out_trade_no': 'ord_test', 'money': '99.00',
                                   'type': 'alipay', 'pid': 123})
    result = EpayProvider().query(_epay_order())
    assert result.state == payment.QUERY_PAID
    assert result.callback.transaction_id == 't-1'
    assert result.callback.amount == '99.00'
    assert result.callback.provider == 'epay'


def test_epay_query_understands_both_response_dialects(monkeypatch):
    """老分支回 ``trade_status`` 字符串，新版本回 ``status`` 数字 —— 两种都要认。"""
    for body, expected in (({'trade_status': 'TRADE_SUCCESS'}, payment.QUERY_PAID),
                           ({'trade_status': 'WAIT_BUYER_PAY'}, payment.QUERY_UNPAID),
                           ({'status': 0}, payment.QUERY_UNPAID)):
        _epay_query_stub(monkeypatch, {'code': 1, 'trade_no': 't-1', 'out_trade_no': 'ord_test',
                                       'money': '99.00', 'type': 'alipay', 'pid': 123, **body})
        assert EpayProvider().query(_epay_order()).state == expected


@pytest.mark.parametrize('body', [
    {'code': 0, 'msg': '订单不存在'},                      # 渠道没查到这个单
    {'code': 1},                                          # 回包里没有任何状态字段
    {'code': 1, 'status': 9},                             # 看不懂的状态码
    {'code': 1, 'status': 1, 'out_trade_no': 'ord_other', 'trade_no': 't'},   # 回了别人的单
    {'code': 1, 'status': 1, 'pid': 999, 'out_trade_no': 'ord_test', 'trade_no': 't'},
    {'code': 1, 'status': 1, 'out_trade_no': 'ord_test'},                    # 声称付款却没有流水号
    'not-a-dict',
])
def test_epay_query_answers_unknown_when_it_cannot_be_trusted(monkeypatch, body):
    """任何「查不动 / 对不上 / 读不懂」都必须是未知，而不是未付款或已付款。"""
    _epay_query_stub(monkeypatch, body)
    assert EpayProvider().query(_epay_order()).state == payment.QUERY_UNKNOWN


def test_epay_query_transport_failure_is_unknown_not_unpaid(monkeypatch, caplog):
    _epay_query_stub(monkeypatch, error=RuntimeError('network down'))
    assert EpayProvider().query(_epay_order()).state == payment.QUERY_UNKNOWN
    monkeypatch.setattr(configs, 'epay_key', '')
    assert EpayProvider().query(_epay_order()).state == payment.QUERY_UNKNOWN


def test_epay_query_logs_never_carry_the_merchant_key(monkeypatch, caplog):
    """易支付的查询参数里带商户密钥 —— 日志只允许出现匿名短码。"""
    _epay_query_stub(monkeypatch, error=RuntimeError('boom'))
    EpayProvider().query(_epay_order())
    assert 'test-secret' not in caplog.text


def test_epay_query_result_still_has_to_match_the_stored_order(monkeypatch, db):
    """查询结果是渠道说了算的输入：金额对不上，照样不能结算。"""
    store.create_order('ord_test', 'buyer@example.com', 'plus-solo-1m', '99',
                       payment_provider='epay', payment_method='alipay', currency='CNY')
    provider = EpayProvider()
    _epay_query_stub(monkeypatch, {'code': 1, 'status': 1, 'trade_no': 't-1',
                                   'out_trade_no': 'ord_test', 'money': '1.00',
                                   'type': 'alipay', 'pid': 123})
    result = provider.query(_epay_order(amount='1.00'))
    assert result.state == payment.QUERY_PAID
    with pytest.raises(payment.PaymentError) as exc:
        payment.validate_callback(provider, result.callback)
    assert exc.value.reason == 'amount_mismatch'


# -------------------------------------------------------------------- 退款

def test_epay_refund_signs_the_request_and_only_trusts_code_1(monkeypatch):
    seen = _epay_query_stub(monkeypatch, {'code': 1, 'msg': '退款成功', 'refund_no': 'r-1'})
    provider = EpayProvider()

    result = provider.refund(_epay_order(), 't-1', Decimal('99'))

    assert result.status == payment.REFUND_SUCCEEDED and result.refund_id == 'r-1'
    params = seen['params']
    assert params['act'] == 'refund' and params['out_trade_no'] == 'ord_test'
    assert params['money'] == '99.00' and params['sign_type'] == 'MD5'
    assert params['trade_no'] == 't-1'
    # 签名覆盖除 sign / sign_type 之外的全部非空参数
    assert params['sign'] == provider.sign({k: v for k, v in params.items() if k != 'sign'})

    for body in ({'code': 0, 'msg': '退款失败'}, {'code': -1}, 'not-a-dict'):
        _epay_query_stub(monkeypatch, body)
        assert provider.refund(_epay_order(), 't-1', Decimal('99')).status == payment.REFUND_FAILED


def test_epay_refund_transport_failure_is_failed_not_success(monkeypatch):
    _epay_query_stub(monkeypatch, error=RuntimeError('timeout'))
    result = EpayProvider().refund(_epay_order(), 't-1', Decimal('99'))
    assert result.status == payment.REFUND_FAILED
    assert result.reason == 'provider_unavailable'


def test_epay_refund_with_an_unparseable_amount_never_reaches_the_channel(monkeypatch):
    seen = _epay_query_stub(monkeypatch, {'code': 1})
    result = EpayProvider().refund(_epay_order(), 't-1', 'abc')
    assert result.status == payment.REFUND_FAILED and result.reason == 'invalid_amount'
    assert 'url' not in seen


# ------------------------------------------------------------ Stripe 查询 / 退款

def _stripe_stub(monkeypatch, *, search=None, refund=None):
    """替换 Stripe 客户端；``search`` / ``refund`` 可以是返回值，也可以是异常实例。"""
    from utils import payment_providers
    calls = {'search': [], 'refund': []}

    def _do_search(params=None):
        calls['search'].append(params)
        if isinstance(search, Exception):
            raise search
        return SimpleNamespace(data=list(search or []))

    def _do_refund(params=None):
        calls['refund'].append(params)
        if isinstance(refund, Exception):
            raise refund
        return refund

    client = SimpleNamespace(v1=SimpleNamespace(
        payment_intents=SimpleNamespace(search=_do_search),
        refunds=SimpleNamespace(create=_do_refund)))
    monkeypatch.setattr(payment_providers, '_stripe_client', lambda: client)
    return calls


def _intent(**changes):
    intent = {'id': 'pi_1', 'status': 'succeeded', 'amount': 9900, 'amount_received': 9900,
              'currency': 'cny', 'metadata': {'order_id': 'ord_test'}}
    intent.update(changes)
    return intent


def test_stripe_query_only_trusts_a_succeeded_intent(monkeypatch):
    provider = StripeProvider()
    _stripe_stub(monkeypatch, search=[_intent()])
    result = provider.query({'order_id': 'ord_test', 'payment_method': 'stripe'})
    assert result.state == payment.QUERY_PAID
    assert result.callback.transaction_id == 'pi_1'
    assert result.callback.amount == '99.00'
    assert result.callback.currency == 'CNY'

    for status, expected in (('canceled', payment.QUERY_UNPAID),
                             ('processing', payment.QUERY_UNKNOWN),
                             ('requires_payment_method', payment.QUERY_UNKNOWN)):
        _stripe_stub(monkeypatch, search=[_intent(status=status)])
        assert provider.query({'order_id': 'ord_test'}).state == expected


def test_stripe_query_is_unknown_whenever_it_cannot_prove_anything(monkeypatch):
    provider = StripeProvider()
    cases = [
        {'search': []},                                                    # 查不到
        {'search': [_intent(metadata={'order_id': 'ord_other'})]},         # 近似命中
        {'search': [_intent(amount=0, amount_received=0)]},                # 没有可用金额
        {'search': [_intent(currency='')]},                                # 没有币种
        {'search': stripe.StripeError('search unavailable')},              # 渠道报错
        {'search': RuntimeError('network')},                               # 传输层异常
    ]
    for case in cases:
        _stripe_stub(monkeypatch, **case)
        assert provider.query({'order_id': 'ord_test'}).state == payment.QUERY_UNKNOWN


def test_stripe_checkout_carries_the_order_id_for_later_reconciliation(monkeypatch):
    """对账与退款都要能从渠道侧按本方订单号反查，所以下单时必须把订单号写进 metadata。"""
    seen = {}
    import stripe as stripe_module
    monkeypatch.setattr(stripe_module, 'StripeClient', lambda *a, **kw: SimpleNamespace(
        v1=SimpleNamespace(checkout=SimpleNamespace(sessions=SimpleNamespace(
            create=lambda **kwargs: (seen.update(kwargs), SimpleNamespace(
                url='https://checkout.stripe.com/c/pay/test'))[1])))))
    StripeProvider().begin({'order_id': 'ord_test', 'amount': '99.00',
                            'tier_id': 'plus-solo-1m', 'email': 'buyer@example.com'})
    assert seen['params']['metadata'] == {'order_id': 'ord_test'}
    assert seen['params']['payment_intent_data']['metadata'] == {'order_id': 'ord_test'}


def test_stripe_refund_amount_and_status_mapping(monkeypatch):
    provider = StripeProvider()
    for status, expected in (('succeeded', payment.REFUND_SUCCEEDED),
                             ('pending', payment.REFUND_PENDING),
                             ('requires_action', payment.REFUND_PENDING),
                             ('failed', payment.REFUND_FAILED),
                             ('canceled', payment.REFUND_FAILED)):
        calls = _stripe_stub(monkeypatch, refund=SimpleNamespace(id='re_1', status=status))
        result = provider.refund({'order_id': 'ord_test'}, 'pi_1', Decimal('99'))
        assert result.status == expected
        assert calls['refund'][0] == {'payment_intent': 'pi_1', 'amount': 9900,
                                      'metadata': {'order_id': 'ord_test'}}


def test_stripe_refund_without_a_channel_transaction_never_calls_the_api(monkeypatch):
    provider = StripeProvider()
    calls = _stripe_stub(monkeypatch, refund=SimpleNamespace(id='re_1', status='succeeded'))
    result = provider.refund({'order_id': 'ord_test'}, '', Decimal('99'))
    assert result.status == payment.REFUND_FAILED and result.reason == 'transaction_unknown'
    assert calls['refund'] == []


def test_stripe_refund_failures_are_reported_as_failed(monkeypatch):
    provider = StripeProvider()
    for error in (stripe.StripeError('refund rejected'), RuntimeError('network')):
        _stripe_stub(monkeypatch, refund=error)
        result = provider.refund({'order_id': 'ord_test'}, 'pi_1', Decimal('99'))
        assert result.status == payment.REFUND_FAILED
