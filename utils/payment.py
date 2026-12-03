"""支付渠道选择与回调结算校验：服务端定价、订单渠道快照、流水防重放。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional

import utils.configs as configs
import utils.store as store
import utils.payment_settings as payment_settings
from utils.Logger import logger


class PaymentError(Exception):
    """支付链路不可用 / 回调校验失败。

    ``reason`` 是固定匿名代码，可直接进日志与审计，不含任何回调原文。
    """

    def __init__(self, message: str, reason: str = "payment_error"):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class VerifiedPaymentReceipt:
    """Internal trusted-adapter fact, never constructed from an HTTP body directly.

    Signature verification and provider querying belong to the adapter. This
    type validates shape; SQLite settlement checks the immutable order snapshot.
    An absent paid_at records money but cannot start a service period.
    """
    order_id: str
    provider: str
    transaction_id: str
    amount_minor: int
    currency: str
    paid_at: int | None
    time_source: str

    def __post_init__(self) -> None:
        for field in ('order_id', 'provider', 'transaction_id', 'currency'):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise PaymentError('Invalid verified receipt', 'invalid_receipt')
            object.__setattr__(self, field, value.strip())
        object.__setattr__(self, 'provider', self.provider.lower())
        object.__setattr__(self, 'currency', self.currency.upper())
        if type(self.amount_minor) is not int or not 0 < self.amount_minor <= 2**63 - 1:
            raise PaymentError('Invalid verified amount', 'invalid_receipt')
        if self.paid_at is not None:
            if type(self.paid_at) is not int or not 0 < self.paid_at <= 2**63 - 1:
                raise PaymentError('Invalid verified payment time', 'invalid_receipt')
            if self.time_source not in ('provider_query', 'provider_callback', 'administrator_verified', 'mock_server_time'):
                raise PaymentError('Unknown payment time source', 'invalid_receipt')
        if self.time_source == 'mock_server_time' and self.provider != 'mock':
            raise PaymentError('Mock time cannot verify a real provider', 'invalid_receipt')
        if self.provider == 'mock' and self.time_source != 'mock_server_time':
            raise PaymentError('Mock receipt requires explicit provenance', 'invalid_receipt')
        if self.paid_at is None and self.time_source != '':
            raise PaymentError('Missing payment time', 'invalid_receipt')


@dataclass(frozen=True)
class ProviderCallback:
    """provider 校验通过后的回调事实（真实渠道必须填满每个字段）。

    ``amount`` / ``currency`` 是**provider 声明的**收款事实；
    它们不会被直接采信，必须与库里的订单逐条比对（见 :func:`validate_callback`）。
    """

    order_id: str
    transaction_id: str
    amount: str
    currency: str
    provider: str
    method: str = ""
    paid_at: int | None = None
    time_source: str = ""
    time_evidence_id: str = ""

    def __post_init__(self) -> None:
        # 标识字段在这里归一化一次：绑定 key 与校验必须用同一个值，否则
        # "txn1" 与 " txn1" 会拼成两个 key，同一笔支付能绑上两张单。
        object.__setattr__(self, "transaction_id", str(self.transaction_id or "").strip())
        if not str(self.order_id or "").strip():
            raise PaymentError("回调缺少订单号", "missing_order_id")
        if not self.transaction_id:
            raise PaymentError("回调缺少支付流水号", "missing_transaction_id")


class MockProvider:
    """演示用：下单后立即视为支付成功，不产生任何真实扣款。

    仅供本地联调与前端验收，需同时设置 ``PAYMENT_PROVIDER=mock`` 和
    ``APP_ENV=development``（或测试隔离环境的 ``test``）。

    它**没有**可校验的签名，因此 ``verify`` 永远返回 ``None``：mock 不接受回调，
    结算只走 ``api_checkout`` 里的 ``auto_settle`` 路径。把 mock 的 verify 留成
    「回显 order_id」曾是一个真实缺口 —— 任何注册用户「建单 + 自投回调」两步就能
    把自己的单置成已支付。宁可在本地联调时少一条路径，也不能留这个形状。
    """

    name = "mock"
    is_mock = True

    def begin(self, order: Dict[str, Any]) -> Dict[str, Any]:
        if configs.app_env not in ('development', 'test'):
            raise PaymentError("当前环境禁止演示支付", "mock_disabled")
        return {"provider": self.name, "order_id": order.get("order_id"), "auto_settle": True}

    def verify(self, payload: Dict[str, Any]) -> Optional[ProviderCallback]:
        """mock 无签名可验 —— 永远判为无效回调（fail-closed）。"""
        logger.warning("[payment] mock provider must not accept payment callbacks")
        return None

    def query(self, order: Dict[str, Any]) -> ProviderQuery:
        """mock 背后没有任何渠道可查 —— 恒为「查不到」，订单保持原样。"""
        return ProviderQuery(QUERY_UNKNOWN)

    def refund(self, order: Dict[str, Any], transaction_id: str, amount: Any) -> ProviderRefund:
        """本地演示渠道：立即视为退款完成，不产生任何真实资金流动。

        与 :meth:`begin` 同样的环境闸门：只有 ``development`` / ``test`` 才可能走到
        这里（``get_provider`` 在其它环境根本不会返回 mock）。
        """
        if configs.app_env not in ('development', 'test'):
            return ProviderRefund(REFUND_FAILED, reason="mock_disabled")
        return ProviderRefund(REFUND_SUCCEEDED, refund_id=f"mock-refund-{order.get('order_id') or ''}")


_PROVIDERS = {"mock": MockProvider, "epay": None, "stripe": None}


def get_provider(name=None, *, for_callback=False):
    """返回当前 provider；未配置 / 未知值返回 None（调用方据此拒绝下单）。"""
    try:
        settings = payment_settings.current()
    except store.StoreError:
        logger.error('[payment] settings unavailable, payment disabled')
        return None
    enabled = [n.strip() for n in settings['payment_provider'].split(',') if n.strip()]
    name = name or (enabled[0] if enabled else '')
    if name not in enabled and not for_callback:
        return None
    if not name:
        return None
    if name == 'mock' and configs.app_env not in ('development', 'test'):
        logger.warning('[payment] mock payment disabled outside local/test environments')
        return None
    from utils.payment_providers import EpayProvider, StripeProvider
    cls = {**_PROVIDERS, "epay": EpayProvider, "stripe": StripeProvider}.get(name)
    if not cls:
        logger.warning("[payment] unknown provider, checkout disabled")
        return None
    provider = cls(settings) if name in ("epay", "stripe") else cls()
    if hasattr(provider, "configured") and not provider.configured():
        return None
    return provider


def payment_methods():
    default = get_provider()
    if default and default.name not in _PROVIDERS:
        return []
    methods = []
    try:
        settings = payment_settings.current()
    except store.StoreError:
        return []
    for name in dict.fromkeys(settings['payment_provider'].split(',')):
        provider = get_provider(name.strip())
        if provider is None:
            continue
        if provider.name == 'epay':
            methods.extend({'value': m, 'label': {'alipay': '支付宝', 'wxpay': '微信支付'}[m]}
                           for m in provider.settings["epay_methods"])
        elif provider.name == 'stripe':
            methods.append({'value': 'stripe', 'label': 'Stripe'})
        elif provider.name == 'mock':
            methods.append({'value': 'mock', 'label': '演示支付'})
    return methods


def provider_for_method(method):
    name = 'epay' if method in ('alipay', 'wxpay') else method
    provider = get_provider(name)
    if not provider or method not in {m['value'] for m in payment_methods()}:
        raise PaymentError('支付方式不可用', 'invalid_method')
    return provider


def provider_for_order(order: Dict[str, Any]):
    """订单快照上的渠道选择 → 现在还能不能拿它收款。

    续付（``/payment/result`` 与 ``/orders/{id}`` 的「继续支付」）必须用**创建订单
    时记录的那一个**渠道与支付方式：订单快照决定金额与币种，改换渠道等于让用户在
    一个和订单不再对应的页面上付款。这里只做一件 ``provider_for_method`` 做不到的
    事 —— 支付方式在订单上是空串（渠道没有子方式）时回落到 provider 自己。

    渠道被关掉、支付方式被下架、订单快照里记的方式已不在当前可选集合里，一律抛
    :class:`PaymentError`：这三种情况下继续跳一个必然失败的支付页，比明确拒绝更糟。
    """
    method = str(order.get('payment_method') or '').strip()
    if method:
        return provider_for_method(method)
    provider = get_provider(str(order.get('payment_provider') or '').strip() or None)
    if not provider:
        raise PaymentError('原支付方式已不可用，请重新下单', 'provider_disabled')
    return provider


def require_provider():
    """取 provider，未配置时抛 :class:`PaymentError`。"""
    provider = get_provider()
    if not provider:
        raise PaymentError("支付渠道暂未开通，请联系客服", "provider_unconfigured")
    return provider


def provider_is_mock() -> bool:
    provider = get_provider()
    return bool(provider and getattr(provider, "is_mock", False))


def expected_currency() -> str:
    return (payment_settings.current()["payment_currency"] or "CNY").upper()


def normalize_amount(value: Any) -> Optional[Decimal]:
    """把回调声明的金额规整成可比较的 ``Decimal``；非法返回 ``None``。

    只接受「主单位十进制字符串/数字」这一种口径（``"99"``、``"99.00"``、``99``）。
    以分为单位上报的渠道（微信 ``total_fee`` 之类）必须由 provider 适配层换算成
    主单位，否则这里会因为差了 100 倍而拒绝对账 —— 这是刻意的：换算口径属于渠道
    适配知识，不该让结算层去猜。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    # 超过两位小数说明口径不是「主单位 × 100」，拒绝而不是四舍五入。
    if -amount.as_tuple().exponent > 2:
        return None
    return amount


@dataclass(frozen=True)
class ProviderQuery:
    """provider **主动查询**渠道后得到的事实（对账兜底用，不参与回调验签）。

    ``state`` 只有三种取值，语义互相排斥：

      - :data:`QUERY_PAID`   —— 渠道声称这笔单已付款，必须携带 :class:`ProviderCallback`；
      - :data:`QUERY_UNPAID` —— 渠道明确回答「未付款」（可以据此作废超时单）；
      - :data:`QUERY_UNKNOWN`—— 查不到 / 查不动 / 回答看不懂。

    它**不是**结算许可：``QUERY_PAID`` 里的 callback 依旧只是一份「渠道说了算」的
    输入，必须走 :func:`validate_callback` 与库里的订单逐条比对（金额、币种、流水号
    归属与重放）。``QUERY_UNKNOWN`` 与 ``QUERY_UNPAID`` 的区别是刻意的：只有拿到
    「未付款」这个**肯定**回答才允许把订单作废，查不动一律按未知处理、订单保持原样。
    """

    state: str
    callback: Optional[ProviderCallback] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "state", str(self.state or "").strip().lower())


QUERY_PAID = "paid"
QUERY_UNPAID = "unpaid"
QUERY_UNKNOWN = "unknown"
_QUERY_STATES = (QUERY_PAID, QUERY_UNPAID, QUERY_UNKNOWN)


def accept_query(provider, result: Any) -> ProviderQuery:
    """校验 provider 的查询结果形状；契约外一律抛 :class:`PaymentError`。

    调用方把这个异常当作「这次没查到」处理（订单保持原样），而不是当作「未付款」——
    形状不对的回包没有任何证据价值。
    """
    if not isinstance(result, ProviderQuery):
        raise PaymentError("渠道查询结果非法", "invalid_query")
    if result.state not in _QUERY_STATES:
        raise PaymentError("渠道查询结果非法", "invalid_query")
    if result.state == QUERY_PAID:
        if not isinstance(result.callback, ProviderCallback):
            raise PaymentError("渠道查询缺少支付事实", "invalid_query")
        if (result.callback.provider or "").lower() != (getattr(provider, "name", "") or "").lower():
            raise PaymentError("渠道查询结果渠道不符", "provider_mismatch")
    return result


def _txn_key(provider_name: str, transaction_id: str) -> str:
    return f"paytxn:{(provider_name or '').lower()}:{transaction_id}"


def _order_txn_key(order_id: str) -> str:
    return f"ordertxn:{order_id}"


def record_settled_transaction(order_id: str, callback: ProviderCallback) -> None:
    """记下「这张单绑定的渠道流水」，供退款时去渠道侧定位单据。

    这是一个**只增不改的旁路索引**，不参与任何权益或结算判断：查不到就退回「主动
    查询渠道」，再查不到就拒绝退款（fail-closed）。写失败只记日志，不影响结算本身。
    """
    if not order_id or not isinstance(callback, ProviderCallback):
        return
    store.set_meta(_order_txn_key(order_id),
                   f"{callback.provider}:{callback.transaction_id}")


def settled_transaction(order_id: str) -> Optional[tuple]:
    """``(provider, transaction_id)``；无记录或读不到时返回 ``None``。"""
    raw = store.get_meta(_order_txn_key(order_id)) if order_id else None
    if not raw or ":" not in raw:
        return None
    provider_name, _, transaction_id = raw.partition(":")
    if not provider_name or not transaction_id:
        return None
    return provider_name, transaction_id


@dataclass(frozen=True)
class ProviderRefund:
    """provider **发起退款**之后渠道侧的状态。

    只有 :data:`REFUND_SUCCEEDED`（渠道确认退款完成）才允许回收权益；``pending``
    （已受理未确认）与 ``failed`` 都不能当作「钱已经退回去了」。
    """

    status: str
    refund_id: str = ""
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", str(self.status or "").strip().lower())
        object.__setattr__(self, "refund_id", str(self.refund_id or "").strip())
        object.__setattr__(self, "reason", str(self.reason or "").strip())


REFUND_SUCCEEDED = "succeeded"
REFUND_PENDING = "pending"
REFUND_FAILED = "failed"
_REFUND_STATES = (REFUND_SUCCEEDED, REFUND_PENDING, REFUND_FAILED)


def accept_refund(provider, result: Any) -> ProviderRefund:
    """校验 provider 的退款结果形状；契约外一律抛 :class:`PaymentError`。

    ``reason`` 只允许承载渠道返回的**匿名短码**，调用方不得回显渠道原文。
    """
    if not isinstance(result, ProviderRefund):
        raise PaymentError("渠道退款结果非法", "invalid_refund")
    if result.status not in _REFUND_STATES:
        raise PaymentError("渠道退款结果非法", "invalid_refund")
    return result


def accept_callback(provider, payload: Dict[str, Any]) -> ProviderCallback:
    """调用 provider 的 ``verify`` 并强制其返回结构化结果。"""
    result = provider.verify(payload)
    if not isinstance(result, ProviderCallback):
        raise PaymentError("回调校验失败", "invalid_callback")
    if (result.provider or "").lower() != (getattr(provider, "name", "") or "").lower():
        raise PaymentError("回调渠道不匹配", "provider_mismatch")
    return result


def verified_receipt(provider, callback: ProviderCallback) -> VerifiedPaymentReceipt:
    """Convert a verified/query adapter result, never raw HTTP time fields."""
    if (not isinstance(callback, ProviderCallback) or getattr(provider, 'is_mock', False)
            or callback.provider == 'mock'
            or callback.provider.lower() != str(getattr(provider, 'name', '')).lower()):
        raise PaymentError('Invalid payment adapter result', 'provider_mismatch')
    amount = normalize_amount(callback.amount)
    if amount is None:
        raise PaymentError('Invalid payment amount', 'invalid_amount')
    return VerifiedPaymentReceipt(
        order_id=callback.order_id, provider=callback.provider,
        transaction_id=callback.transaction_id, amount_minor=int(amount * 100),
        currency=callback.currency, paid_at=callback.paid_at, time_source=callback.time_source,
    )


def reconcile_receipt_time(receipt: VerifiedPaymentReceipt, evidence_id: str = '', *, now=None):
    """Use trusted adapter evidence to repair known money before service delivery.

    This explicit path does not weaken store.settle_verified_payment's conflict
    rules. Lost evidence on a later notification cannot erase an already known
    timestamp, and conflicting money can never trigger a time-only repair.
    """
    from utils import payment_store
    previous = payment_store.get_receipt(receipt.provider, receipt.transaction_id)
    if previous is None:
        return receipt
    if previous['order_id'] != receipt.order_id:
        raise PaymentError('Payment transaction already bound', 'transaction_replay')
    for key in ('provider', 'transaction_id', 'amount_minor', 'currency'):
        if previous[key] != getattr(receipt, key):
            raise PaymentError('Payment facts conflict', 'receipt_conflict')
    if previous['paid_at'] is None and receipt.paid_at is not None and evidence_id:
        payment_store.verify_receipt_time(receipt.provider, receipt.transaction_id,
            receipt.paid_at, receipt.time_source, evidence_id, now=now)
    elif previous['paid_at'] is not None and receipt.paid_at is None:
        # Verification failure today cannot undo yesterday's verified fact.
        return VerifiedPaymentReceipt(receipt.order_id, receipt.provider, receipt.transaction_id,
            receipt.amount_minor, receipt.currency, previous['paid_at'], previous['time_source'])
    return receipt


def mock_receipt(provider, order: Dict[str, Any], *, now: int) -> VerifiedPaymentReceipt:
    """Only the local mock checkout may create a server-clock simulated fact."""
    if (not isinstance(provider, MockProvider) or provider.name != 'mock'
            or configs.app_env not in ('development', 'test')
            or order.get('payment_provider') != 'mock'):
        raise PaymentError('Mock settlement is disabled', 'mock_disabled')
    transaction_id = 'mock-' + order['order_id']
    previous = store.get_payment_receipt('mock', transaction_id)
    return VerifiedPaymentReceipt(
        order_id=order['order_id'], provider='mock', transaction_id=transaction_id,
        amount_minor=order['amount_minor'], currency=order['currency'],
        paid_at=previous['paid_at'] if previous else now, time_source='mock_server_time',
    )


def validate_callback(provider, callback: ProviderCallback, *, bind_transaction: bool = True) -> Dict[str, Any]:
    """结算前的服务端校验，返回已核验的订单行。

    只回答「这笔回调能否安全地激活这张单」，不做任何状态流转 —— 调用方拿到订单后
    自行走 ``_fulfil_order``。任何一条不满足都抛 :class:`PaymentError`（带匿名
    ``reason``）；数据层故障抛 :class:`store.StoreError`，语义是「重投」。
    """
    order = store.get_order(callback.order_id, strict=True)
    if not order:
        raise PaymentError("订单不存在", "unknown_order")

    if order.get('payment_provider') and order['payment_provider'] != callback.provider:
        raise PaymentError('订单支付渠道不符', 'provider_mismatch')
    if callback.provider in ('epay', 'stripe') and not order.get('payment_provider'):
        raise PaymentError('订单缺少支付渠道快照', 'provider_mismatch')
    if order.get('payment_method') and callback.method != order['payment_method']:
        raise PaymentError('订单支付方式不符', 'method_mismatch')

    status = (order.get("status") or "").lower()
    if status not in ("pending", "paid"):
        # failed / expired 单不再接受支付事实，避免把已作废的单重新激活。
        raise PaymentError("订单状态不接受支付", "order_not_payable")

    declared = normalize_amount(callback.amount)
    if declared is None:
        raise PaymentError("回调金额非法", "invalid_amount")
    expected = normalize_amount(order.get("amount"))
    if expected is None or declared != expected:
        # 金额不一致：不给任何「接近」的余地，也不回显两个数字。
        raise PaymentError("回调金额与订单不符", "amount_mismatch")

    currency = (callback.currency or "").strip().upper()
    if not currency or currency != (order.get("currency") or expected_currency()):
        raise PaymentError("回调币种不符", "currency_mismatch")

    if not bind_transaction:
        return order
    key = _txn_key(callback.provider, callback.transaction_id)
    # 认领流水号必须是**一个**事务：旧的 get_meta -> set_meta 两步里，两个并发回调
    # 都能读到「未绑定」再各自写入，同一个支付流水号就把两张单都结算了。
    # 存储层故障抛 StoreError（语义是「重投」），绝不降级成「当作没绑过」——
    # 后者会把一次数据库打嗝变成一次放行。
    outcome = store.bind_payment_transaction(key, callback.order_id)
    if outcome == store.PAYMENT_TXN_CONFLICT:
        # 同一个支付流水号被用来激活另一张单 —— 要么是重放攻击，要么是渠道对账错乱，
        # 两种都不该自动放行。
        logger.error("[payment] provider transaction already bound to another order")
        raise PaymentError("支付流水号已被使用", "transaction_replay")
    if outcome not in (store.PAYMENT_TXN_BOUND, store.PAYMENT_TXN_IDEMPOTENT):
        # 存储层给了契约外的结果。语义上这仍属数据层异常（不是「这笔回调不合法」），
        # 所以按 StoreError 处理：让网关重投，而不是回 400 把这笔钱丢掉。
        logger.error("[payment] unexpected provider transaction binding outcome")
        raise store.StoreError("payment transaction binding outcome unknown")

    return order
