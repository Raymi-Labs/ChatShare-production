"""易支付 MD5 协议与 Stripe Checkout；所有金额均来自订单快照。
除下单（``begin``）与回调验签（``verify``）之外，本模块还给两个渠道实现**主动查询**
（``query``）与**退款**（``refund``）：前者是对账兜底的入口（回调会丢、会延迟），
后者是运营侧的逆向操作。两者都只是「渠道适配层」——它们把渠道的回答原样翻译成
:class:`~utils.payment.ProviderQuery` / :class:`~utils.payment.ProviderRefund`，
不自己做任何权益或金额裁决（那是 ``payment.validate_callback`` 与订单快照的事）。
"""
import hashlib
import hmac
from dataclasses import replace
from datetime import datetime
import json
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from decimal import Decimal
from urllib.parse import urlencode, urlsplit

import stripe

from utils import configs, payment_settings
from utils.Logger import logger
from utils.payment import (
    PaymentError,
    ProviderCallback,
    ProviderQuery,
    ProviderRefund,
    QUERY_PAID,
    QUERY_UNKNOWN,
    QUERY_UNPAID,
    REFUND_FAILED,
    REFUND_PENDING,
    REFUND_SUCCEEDED,
)


def valid_url(value):
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return bool(parsed.scheme == 'https' and parsed.netloc and not parsed.username
                and not parsed.password and not parsed.query and not parsed.fragment)


def public_url(settings):
    value = settings["payment_public_url"]
    if not valid_url(value):
        raise PaymentError('请配置 HTTPS 支付回调域名', 'provider_unconfigured')
    return value


def return_url(order, settings):
    return public_url(settings) + '/payment/result?' + urlencode({'order_id': order['order_id']})


def _as_text(value):
    """渠道回包字段 → 去空白字符串。数字 / 布尔 / 缺失一律归一化，调用方不做类型猜测。"""
    if value is None or isinstance(value, bool):
        return '' if value is None else str(value).lower()
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _http_get_json(url, params):
    """GET 一个 JSON 回包；网络层与解析层异常都向上抛，由调用方降级成「未知」。

    注意：**不要**把 ``url`` / ``params`` 写进日志 —— 易支付的查询与退款参数里带商户
    密钥。日志只允许出现匿名短码。
    """
    from curl_cffi import requests as cffi_requests

    response = cffi_requests.get(url, params=params,
                                 timeout=configs.payment_query_timeout_seconds)
    if getattr(response, 'status_code', 0) != 200:
        raise PaymentError('渠道无响应', 'provider_unavailable')
    return response.json()


def _stripe_client(settings=None):
    """Stripe 客户端（查询 / 退款路径用）。下单路径有自己的超时，刻意不复用。

    ``settings`` 不传就现场解析 —— 与 ``EpayProvider`` / ``StripeProvider`` 的
    ``__init__`` 同一套写法。两个调用点（``_find_intent`` / ``refund``）本来就不传参，
    所以这里必须可零参调用：签名原先要求一个必填的 ``settings``，而调用点没给，
    Stripe 的查询与退款路径会直接抛 ``TypeError``（演练 S0 自检即由此变红）。
    """
    if settings is None:
        settings = payment_settings.current()
    return stripe.StripeClient(settings['stripe_secret_key'],
                               http_client=stripe.RequestsClient(
                                   timeout=configs.payment_query_timeout_seconds),
                               max_network_retries=1)


# 易支付 ``api.php?act=order`` 的回包只有两种口径：新版本用 ``status``（1/0），
# 老分支用回调那套 ``trade_status`` 字符串。两种都认，都认不出来就是「未知」。
_EPAY_PAID_TRADE_STATUS = ('TRADE_SUCCESS', 'TRADE_FINISHED')
_EPAY_UNPAID_TRADE_STATUS = ('WAIT_BUYER_PAY', 'TRADE_CLOSED')


def _epay_query_state(body):
    status = _as_text(body.get('status'))
    if status:
        if status == '1':
            return QUERY_PAID
        if status == '0':
            return QUERY_UNPAID
        return QUERY_UNKNOWN
    trade_status = _as_text(body.get('trade_status')).upper()
    if trade_status in _EPAY_PAID_TRADE_STATUS:
        return QUERY_PAID
    if trade_status in _EPAY_UNPAID_TRADE_STATUS:
        return QUERY_UNPAID
    return QUERY_UNKNOWN


class EpayProvider:
    name = 'epay'

    def __init__(self, settings=None):
        self.settings = settings if settings is not None else payment_settings.current()

    def configured(self):
        return bool(valid_url(self.settings['payment_public_url']) and valid_url(self.settings['epay_url'])
                    and self.settings['epay_pid'] and self.settings['epay_key']
                    and self.settings['payment_currency'] == 'CNY'
                    and self.settings['epay_methods']
                    and set(self.settings['epay_methods']) <= {'alipay', 'wxpay'})

    def sign(self, params):
        text = '&'.join(f'{k}={params[k]}' for k in sorted(params)
                        if k not in ('sign', 'sign_type') and params[k] != '')
        return hashlib.md5((text + self.settings['epay_key']).encode('utf-8')).hexdigest()

    def begin(self, order):
        if not self.configured():
            raise PaymentError('易支付配置不完整', 'provider_unconfigured')
        method = order['payment_method']
        if method not in self.settings['epay_methods']:
            raise PaymentError('不支持的支付方式', 'invalid_method')
        params = {'pid': self.settings['epay_pid'], 'type': method,
                  'out_trade_no': order['order_id'], 'name': order['tier_id'],
                  'money': format(Decimal(order['amount']), '.2f'),
                  'notify_url': public_url(self.settings) + '/api/payment/epay/notify',
                  'return_url': return_url(order, self.settings)}
        params['sign'] = self.sign(params)
        params['sign_type'] = 'MD5'
        return {'provider': self.name, 'redirect_url': self.settings['epay_url'] + '/submit.php?' + urlencode(params)}

    def verify(self, payload):
        if not self.configured() or not isinstance(payload, dict):
            return None
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in payload.items()):
            return None
        signature = payload.get('sign', '')
        if len(signature) != 32 or any(c not in '0123456789abcdef' for c in signature):
            return None
        if (payload.get('sign_type', 'MD5') != 'MD5'
                or not hmac.compare_digest(self.sign(payload), payload.get('sign', ''))
                or payload.get('pid') != self.settings['epay_pid']
                or payload.get('trade_status') != 'TRADE_SUCCESS'
                or payload.get('type') not in ('alipay', 'wxpay')):
            return None
        # This protocol does not define a trustworthy success timestamp here.
        # Keep paid_at unknown even if an unrecognized payload field resembles time.
        callback = ProviderCallback(order_id=payload.get('out_trade_no', ''),
                                transaction_id=payload.get('trade_no', ''),
                                amount=payload.get('money', ''), currency='CNY',
                                provider=self.name, method=payload.get('type', ''))
        # A signed notification proves money, but its undocumented time fields
        # do not. Resolve the documented query endtime only after verification.
        if not self.settings.get('epay_timezone'):
            return callback
        result = self.query({'order_id': callback.order_id, 'amount': callback.amount,
                             'payment_method': callback.method})
        evidence = result.callback
        if (result.state == QUERY_PAID and evidence is not None
                and evidence.paid_at is not None
                and evidence.transaction_id == callback.transaction_id
                and Decimal(evidence.amount) == Decimal(callback.amount)
                and evidence.currency == callback.currency):
            return replace(callback, paid_at=evidence.paid_at, time_source='provider_query',
                           time_evidence_id=evidence.time_evidence_id)
        return callback

    # ------------------------------------------------------------ 主动查询 / 退款

    def query(self, order):
        """``api.php?act=order`` 主动查询订单真实支付状态（对账兜底用）。

        回包是渠道说了算的输入，这里只回答「渠道声称它付没付」：

          - ``out_trade_no`` / ``pid`` 与本次查询不符 → 当作查不到。渠道回了别人的单
            时，拿它去结算本方订单是最坏的一种放行；
          - ``money`` 原样带出去，由 ``payment.validate_callback`` 与订单快照比对；
          - ``type``（渠道报告的支付方式）只用于**告警**，不用来拼 callback：本次查询
            是本方用自己商户号 + 自己订单号发起的，方式由订单快照说了算。若把渠道的
            命名差异（如分支里的 ``weixin``）当成本方式不符，已付款的单会被永久卡在
            pending —— 那正是本功能要修的问题。
        """
        if not self.configured() or not isinstance(order, dict):
            return ProviderQuery(QUERY_UNKNOWN)
        order_id = _as_text(order.get('order_id'))
        if not order_id:
            return ProviderQuery(QUERY_UNKNOWN)
        try:
            body = _http_get_json(self.settings['epay_url'] + '/api.php',
                                  {'act': 'order', 'pid': self.settings['epay_pid'],
                                   'key': self.settings['epay_key'], 'out_trade_no': order_id})
        except Exception:
            logger.warning('[payment] epay order query unavailable')
            return ProviderQuery(QUERY_UNKNOWN)
        if not isinstance(body, dict) or _as_text(body.get('code')) != '1':
            # 查不动、单不存在、渠道在维护 —— 一律「未知」，订单保持原样。
            logger.warning('[payment] epay order query returned no usable body')
            return ProviderQuery(QUERY_UNKNOWN)
        state = _epay_query_state(body)
        if state != QUERY_PAID:
            return ProviderQuery(state)
        if _as_text(body.get('out_trade_no')) != order_id:
            logger.error('[payment] epay order query returned a different order id')
            return ProviderQuery(QUERY_UNKNOWN)
        pid = _as_text(body.get('pid'))
        if pid and pid != _as_text(self.settings['epay_pid']):
            logger.error('[payment] epay order query returned a different merchant id')
            return ProviderQuery(QUERY_UNKNOWN)
        reported_method = _as_text(body.get('type'))
        if reported_method and reported_method in self.settings['epay_methods'] \
                and reported_method != (order.get('payment_method') or ''):
            logger.warning('[payment] epay order query reports a different payment method')
        try:
            callback = ProviderCallback(order_id=order_id,
                                        transaction_id=_as_text(body.get('trade_no')),
                                        amount=_as_text(body.get('money')), currency='CNY',
                                        provider=self.name,
                                        method=(order.get('payment_method') or ''))
        except PaymentError:
            # 声称已付款却没有渠道流水号：这份回包不足以对账，当作查不到。
            logger.error('[payment] epay order query missing transaction identity')
            return ProviderQuery(QUERY_UNKNOWN)
        paid_at, evidence_id = self._success_time(body, order, callback)
        if paid_at is not None:
            callback = replace(callback, paid_at=paid_at, time_source='provider_query',
                               time_evidence_id=evidence_id)
        return ProviderQuery(QUERY_PAID, callback)

    def _success_time(self, body, order, callback):
        from utils.payment import normalize_amount
        zone = self.settings.get('epay_timezone')
        if (not zone or _as_text(body.get('pid')) != _as_text(self.settings['epay_pid'])
                or normalize_amount(callback.amount) is None
                or normalize_amount(callback.amount) != normalize_amount(order.get('amount'))):
            return None, ''
        try:
            local = datetime.strptime(body.get('endtime', ''), '%Y-%m-%d %H:%M:%S')
            tz = ZoneInfo(zone)
            first, second = local.replace(tzinfo=tz, fold=0), local.replace(tzinfo=tz, fold=1)
            # Ambiguous/gap wall times are not sufficient evidence.
            if first.utcoffset() != second.utcoffset():
                return None, ''
            stamp = int(first.timestamp())
            if datetime.fromtimestamp(stamp, tz).replace(tzinfo=None) != local or not 0 < stamp <= time.time():
                return None, ''
        except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
            return None, ''
        facts = [self.settings['epay_pid'], callback.order_id, callback.transaction_id,
                 str(normalize_amount(callback.amount)), 'CNY', body['endtime'], zone]
        evidence = 'epay-order:' + hashlib.sha256(json.dumps(facts).encode()).hexdigest()
        return stamp, evidence

    def refund(self, order, transaction_id, amount):
        """``api.php?act=refund`` 全额退款。只认 ``code == 1``，其余一律按失败处理。

        签名口径与下单一致（非空参数按字典序拼接后追加商户密钥，排除 ``sign`` /
        ``sign_type``）。渠道分支若使用不同的签名约定会返回 ``code != 1``，表现为
        ``provider_rejected`` —— 失败是显式的，权益不会被回收。
        """
        if not self.configured():
            return ProviderRefund(REFUND_FAILED, reason='provider_unconfigured')
        order_id = _as_text((order or {}).get('order_id'))
        if not order_id:
            return ProviderRefund(REFUND_FAILED, reason='invalid_order')
        try:
            money = format(Decimal(str(amount)), '.2f')
        except Exception:
            return ProviderRefund(REFUND_FAILED, reason='invalid_amount')
        params = {'act': 'refund', 'pid': self.settings['epay_pid'], 'out_trade_no': order_id,
                  'money': money, 'desc': 'refund'}
        if transaction_id:
            # 部分分支按平台流水号退款，能带上就带上（本方订单号同理必带）。
            params['trade_no'] = _as_text(transaction_id)
        params['sign'] = self.sign(params)
        params['sign_type'] = 'MD5'
        try:
            body = _http_get_json(self.settings['epay_url'] + '/api.php', params)
        except Exception:
            logger.error('[payment] epay refund request unavailable')
            return ProviderRefund(REFUND_FAILED, reason='provider_unavailable')
        if not isinstance(body, dict) or _as_text(body.get('code')) != '1':
            logger.error('[payment] epay refund rejected by provider')
            return ProviderRefund(REFUND_FAILED, reason='provider_rejected')
        return ProviderRefund(REFUND_SUCCEEDED,
                              refund_id=_as_text(body.get('refund_no')) or _as_text(body.get('trade_no')))


class StripeProvider:
    name = 'stripe'

    def __init__(self, settings=None):
        self.settings = settings if settings is not None else payment_settings.current()

    def configured(self):
        # 当前商城以人民币定价；不对同一价格数字隐式换币。
        return bool(valid_url(self.settings['payment_public_url'])
                    and self.settings['stripe_secret_key'].startswith(('sk_', 'rk_'))
                    and self.settings['stripe_webhook_secret'].startswith('whsec_')
                    and self.settings['payment_currency'] == 'CNY')

    def begin(self, order):
        if not self.configured():
            raise PaymentError('Stripe 配置不完整', 'provider_unconfigured')
        from utils.payment import normalize_amount
        amount = normalize_amount(order['amount'])
        if amount is None or amount <= 0:
            raise PaymentError('订单金额非法', 'invalid_amount')
        try:
            client = stripe.StripeClient(self.settings['stripe_secret_key'],
                                         http_client=stripe.RequestsClient(timeout=20), max_network_retries=1)
            session = client.v1.checkout.sessions.create(params={
                'mode': 'payment', 'client_reference_id': order['order_id'],
                'adaptive_pricing': {'enabled': False},
                'customer_email': order['email'],
                # 订单号写进 Session 与 PaymentIntent 的 metadata：对账与退款都要能从
                # 渠道侧按本方订单号反查（Stripe 不支持按 client_reference_id 过滤）。
                'metadata': {'order_id': order['order_id']},
                'payment_intent_data': {'metadata': {'order_id': order['order_id']}},
                'success_url': return_url(order, self.settings), 'cancel_url': return_url(order, self.settings),
                'line_items': [{'price_data': {'currency': 'cny', 'unit_amount': int(amount * 100),
                                             'product_data': {'name': order['tier_id']}}, 'quantity': 1}],
            }, options={'idempotency_key': 'checkout-' + order['order_id']})
            if not session.url or urlsplit(session.url).scheme != 'https':
                raise PaymentError('Stripe 未返回支付地址', 'provider_unavailable')
            return {'provider': self.name, 'redirect_url': session.url}
        except stripe.StripeError as exc:
            raise PaymentError('暂时无法发起 Stripe 支付，请稍后重试', 'provider_unavailable') from exc

    def verify(self, payload):
        if not self.configured() or not isinstance(payload, dict):
            return None
        try:
            event = stripe.Webhook.construct_event(payload.get('raw_body', b''),
                                                    payload.get('signature', ''),
                                                    self.settings['stripe_webhook_secret'], tolerance=300)
        except (ValueError, stripe.SignatureVerificationError):
            return None
        if event['type'] not in ('checkout.session.completed', 'checkout.session.async_payment_succeeded'):
            raise PaymentError('忽略非支付完成事件', 'ignored_event')
        session = event['data']['object']
        if session.get('mode') != 'payment' or session.get('payment_status') != 'paid':
            raise PaymentError('等待支付完成', 'ignored_event')
        amount = session.get('amount_total')
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0 or session.get('currency') != 'cny':
            return None
        # Session/event creation and webhook signature timestamps are not a
        # verified payment-success time. A documented provider query must supply
        # that separately; missing evidence stays pending_time_verification.
        callback = ProviderCallback(order_id=session.get('client_reference_id', ''),
                                transaction_id=session.get('payment_intent', ''),
                                amount=format(Decimal(amount) / 100, '.2f'), currency='CNY',
                                provider=self.name, method='stripe')
        if (session.get('livemode') is self._livemode()
                and event.get('livemode') is self._livemode()
                and not event.get('account')
                and (session.get('metadata') or {}).get('order_id') == callback.order_id):
            paid_at, evidence = self._success_time(callback)
            if paid_at is not None:
                callback = replace(callback, paid_at=paid_at, time_source='provider_query',
                                   time_evidence_id=evidence)
        return callback

    def _livemode(self):
        key = self.settings.get('stripe_secret_key', '')
        if key.startswith(('sk_test_', 'rk_test_')):
            return False
        if key.startswith(('sk_live_', 'rk_live_')):
            return True
        return None

    def _matches_intent(self, obj, callback):
        from utils.payment import normalize_amount
        expected = normalize_amount(callback.amount)
        return (isinstance(obj, dict) and expected is not None
                and obj.get('id') == callback.transaction_id
                and (obj.get('metadata') or {}).get('order_id') == callback.order_id
                and obj.get('status') == 'succeeded'
                and type(obj.get('amount_received')) is int
                and obj['amount_received'] == int(expected * 100)
                and type(obj.get('amount')) is int and obj['amount'] == int(expected * 100)
                and obj.get('currency') == callback.currency.lower()
                and self._livemode() is not None and obj.get('livemode') is self._livemode())

    def _success_time(self, callback, intent=None):
        """One canonical PI success event for callbacks and queries, not delivery time.

        Stripe retains listable events for 30 days. Missing/old/contradictory
        evidence stays unknown; network failure never invents a start date.
        """
        now = int(time.time())
        try:
            client = _stripe_client(self.settings)
            intent = intent or client.v1.payment_intents.retrieve(callback.transaction_id)
            if not self._matches_intent(intent, callback):
                return None, ''
            created = intent.get('created')
            if type(created) is not int or not 0 < created <= now:
                return None, ''
            # Bound each call and pagination, without treating incomplete scans
            # as authoritative. SDK requests have their configured timeout.
            params = {'type': 'payment_intent.succeeded', 'limit': 100,
                      'created': {'gte': max(created, now - 30 * 86400), 'lte': now}}
            seen = set()
            for _ in range(100):
                page = client.v1.events.list(params=params)
                rows = page.get('data', [])
                for event in rows:
                    if (event.get('type') != 'payment_intent.succeeded'
                            or event.get('livemode') is not self._livemode() or event.get('account')
                            or not self._matches_intent((event.get('data') or {}).get('object'), callback)):
                        continue
                    stamp = event.get('created')
                    eid = event.get('id')
                    if (type(stamp) is int and max(created, now - 30 * 86400) <= stamp <= now and stamp > 0
                            and isinstance(eid, str) and eid.startswith('evt_')):
                        return stamp, eid
                if not page.get('has_more'):
                    break
                cursor = rows[-1].get('id') if rows else None
                if not cursor or cursor in seen:
                    break
                seen.add(cursor)
                params = {**params, 'starting_after': cursor}
        except Exception:
            logger.warning('[payment] stripe payment success evidence unavailable')
        return None, ''

    # ------------------------------------------------------------ 主动查询 / 退款

    def _find_intent(self, order_id):
        """按 metadata.order_id 反查 PaymentIntent；查不到返回 None（不是「未付款」）。"""
        try:
            found = _stripe_client().v1.payment_intents.search(
                params={'query': f"metadata['order_id']:'{order_id}'", 'limit': 1})
        except stripe.StripeError:
            logger.warning('[payment] stripe payment intent search unavailable')
            return None
        except Exception:
            logger.warning('[payment] stripe payment intent search unavailable')
            return None
        data = list(getattr(found, 'data', None) or [])
        if not data:
            return None
        intent = data[0]
        # search 是文本检索，可能命中近似项；订单号必须逐字相符才算查到。
        if (intent.get('metadata') or {}).get('order_id') != order_id:
            return None
        return intent

    def query(self, order):
        """按 PaymentIntent 主动查询真实收款状态（对账兜底用）。

        Checkout Session 只是收银台页面，``payment_intent`` 才是钱。只信
        ``succeeded``：``canceled`` 是明确的「没付成」（可作废超时单），其余中间态
        一律「未知」——订单保持 pending，等回调或下一轮对账。
        """
        if not self.configured() or not isinstance(order, dict):
            return ProviderQuery(QUERY_UNKNOWN)
        order_id = _as_text(order.get('order_id'))
        if not order_id:
            return ProviderQuery(QUERY_UNKNOWN)
        intent = self._find_intent(order_id)
        if not intent:
            return ProviderQuery(QUERY_UNKNOWN)
        status = _as_text(intent.get('status')).lower()
        if status == 'canceled':
            return ProviderQuery(QUERY_UNPAID)
        if status != 'succeeded':
            return ProviderQuery(QUERY_UNKNOWN)
        received = intent.get('amount_received')
        amount = received if isinstance(received, int) and not isinstance(received, bool) \
            and received > 0 else intent.get('amount')
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            logger.error('[payment] stripe payment intent has no usable amount')
            return ProviderQuery(QUERY_UNKNOWN)
        currency = _as_text(intent.get('currency')).upper()
        if not currency:
            return ProviderQuery(QUERY_UNKNOWN)
        callback = ProviderCallback(
            order_id=order_id, transaction_id=_as_text(intent.get('id')),
            amount=format(Decimal(amount) / 100, '.2f'), currency=currency,
            provider=self.name, method='stripe')
        paid_at, evidence = self._success_time(callback, intent)
        if paid_at is not None:
            callback = replace(callback, paid_at=paid_at, time_source='provider_query',
                               time_evidence_id=evidence)
        return ProviderQuery(QUERY_PAID, callback)

    def refund(self, order, transaction_id, amount):
        """按 PaymentIntent 全额退款。只有 ``succeeded`` 才算退款完成。"""
        if not self.configured():
            return ProviderRefund(REFUND_FAILED, reason='provider_unconfigured')
        intent = _as_text(transaction_id)
        if not intent:
            return ProviderRefund(REFUND_FAILED, reason='transaction_unknown')
        try:
            cents = int((Decimal(str(amount)) * 100).to_integral_value())
        except Exception:
            return ProviderRefund(REFUND_FAILED, reason='invalid_amount')
        if cents <= 0:
            return ProviderRefund(REFUND_FAILED, reason='invalid_amount')
        try:
            refund = _stripe_client().v1.refunds.create(params={
                'payment_intent': intent, 'amount': cents,
                'metadata': {'order_id': _as_text((order or {}).get('order_id'))},
            })
        except stripe.StripeError:
            logger.error('[payment] stripe refund request failed')
            return ProviderRefund(REFUND_FAILED, reason='provider_unavailable')
        except Exception:
            logger.error('[payment] stripe refund request failed')
            return ProviderRefund(REFUND_FAILED, reason='provider_unavailable')
        status = _as_text(getattr(refund, 'status', '')).lower()
        refund_id = _as_text(getattr(refund, 'id', ''))
        if status == 'succeeded':
            return ProviderRefund(REFUND_SUCCEEDED, refund_id=refund_id)
        if status in ('pending', 'requires_action'):
            # 已受理未确认：钱还没回去，权益不能在此时回收。
            return ProviderRefund(REFUND_PENDING, refund_id=refund_id, reason='provider_pending')
        return ProviderRefund(REFUND_FAILED, reason='provider_rejected')
