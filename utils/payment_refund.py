"""退款：渠道侧发起退款 + 回收权益 + 完整审计链。

在此之前退款只能靠人工改数据库 —— 既没有凭据（渠道侧到底退没退），也没有记录
（谁在什么时候把哪张单改了）。本模块把退款做成一条**可追溯的状态流转**：

  ``paid -> refunding -> refunded``（渠道确认退款完成）
  ``paid -> refunding -> paid``     （渠道拒退 / 请求失败，权益原样还给用户）

只有渠道明确回答「退款成功」（``REFUND_SUCCEEDED``）才置 ``refunded`` 并回收权益；
``pending``（已受理未确认）停在 ``refunding``，等渠道确认 —— 既不改回 ``paid``（钱
正在退），也不当作已退（钱还没到账）。

只支持**全额退款**：按订单金额逐分退款。部分退款会让「回收多少权益」变成一个没有
正确答案的问题（订单是权益的最小粒度），因此直接拒绝而不是猜一个比例。

认领（``claim_order_refund``）是原子的：运营者手抖点两次、或两个人同时点，只有一次
会真正打到渠道，不会退两笔钱。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import utils.audit as audit
import utils.payment as payment
import utils.store as store
from utils.Logger import logger

# 退款结论。``refunded`` / ``pending`` / ``failed`` 都代表「渠道已经受理过这次请求」，
# ``refused`` 代表请求根本没发出去（参数、状态或渠道不可用）。
STATUS_REFUNDED = "refunded"
STATUS_PENDING = "pending"
STATUS_FAILED = "failed"
STATUS_REFUSED = "refused"


def _outcome(status: str, reason: str = "", order: Optional[Dict[str, Any]] = None,
             refund_id: str = "", revoked: bool = False) -> Dict[str, Any]:
    return {"status": status, "reason": reason, "refund_id": refund_id,
            "revoked": revoked, "order": order or {}}


def _subject(order: Dict[str, Any]) -> str:
    return audit.subject_id((order or {}).get("email") or "")


def _refuse(order: Optional[Dict[str, Any]], reason: str) -> Dict[str, Any]:
    """参数 / 状态层面的拒绝：没有向渠道发过任何请求。"""
    if order:
        audit.record("payment.refund_rejected", ok=False, subject=_subject(order),
                     detail={"order_id": order.get("order_id"), "reason": reason,
                             "source": "admin"})
    return _outcome(STATUS_REFUSED, reason, order)


def resolve_transaction(order: Dict[str, Any], provider) -> str:
    """定位这张单在渠道侧的支付流水号。

    先查本地旁路索引（结算时记下的），没有再主动问一次渠道（覆盖本功能上线之前创建的
    订单）。**查不到不是「不用退」**：纯人民币渠道（易支付）可以只凭本方订单号退款，
    所以这里返回空串，由 provider 决定自己能不能退（Stripe 会明确拒绝并给出
    ``transaction_unknown``）。
    """
    order_id = str((order or {}).get("order_id") or "").strip()
    stored = payment.settled_transaction(order_id)
    if stored and stored[0].lower() == (getattr(provider, "name", "") or "").lower():
        return stored[1]
    try:
        result = payment.accept_query(provider, provider.query(order))
    except (payment.PaymentError, store.StoreError):
        return ""
    except Exception:
        return ""
    if result.state == payment.QUERY_PAID and isinstance(result.callback, payment.ProviderCallback):
        return result.callback.transaction_id
    return ""


def _revoke_entitlement(order: Dict[str, Any]) -> bool:
    """退款成功后回收权益：把该用户的 Seed 绑定一并冻结。

    「停套餐」不需要这一步 —— 权益是从订单算出来的，订单不再是 ``paid`` 的那一刻
    套餐就没了。冻结绑定是为了把账号放回池子给别的用户用，属于服务落地。失败不影响
    退款结论：``seed_lifecycle.freeze_expired_seeds`` 每分钟扫一次，会在下一轮补上。
    """
    email = (order or {}).get("email") or ""
    if not email:
        return False
    try:
        row = store.get_user_auth(email) or {}
    except Exception:
        return False
    seed = row.get("seed") or ""
    if not seed:
        return False
    from utils import seed_lifecycle
    try:
        return seed_lifecycle.freeze_if_expired(seed) == "frozen"
    except Exception:
        logger.error("[payment] refund entitlement freeze failed")
        return False


def refund_order(order_id: str, *, actor: str = "operator") -> Dict[str, Any]:
    """对一张**已支付**订单发起全额退款。

    返回 ``{"status", "reason", "refund_id", "revoked", "order"}``；``status`` 见模块
    文档，``revoked`` 只表示「Seed 绑定是否被冻结」（用户手里可能还有从未用过的注册
    试用之类的其它权益，此时绑定不冻结是正确结果）。数据层故障抛
    :class:`store.StoreError`（调用方据此回 503，而不是谎报结果）。
    """
    order = store.get_order(order_id, strict=True)
    if not order:
        return _refuse(None, "unknown_order")
    status = (order.get("status") or "").lower()
    if status == "refunded":
        return _refuse(order, "already_refunded")
    if status == "refunding":
        return _refuse(order, "refund_in_progress")
    if status != "paid":
        # 未付款 / 已作废的单没有可退的钱。允许在这里退等于凭空发钱。
        return _refuse(order, "order_not_paid")

    amount = payment.normalize_amount(order.get("amount"))
    if amount is None or amount <= 0:
        # 金额读不出来就无法确定「退多少」；全额退款不允许退一个猜出来的数字。
        return _refuse(order, "invalid_amount")

    provider_name = str(order.get("payment_provider") or "").strip()
    provider = payment.get_provider(provider_name) if provider_name else None
    if provider is None:
        # 渠道已下线 / 配置被摘掉：本地不知道该怎么退，也不该假装退成了。
        return _refuse(order, "provider_unconfigured")

    # 认领必须在调用渠道**之前**：两个并发请求只允许一个打到渠道。
    if not store.claim_order_refund(order_id):
        fresh = store.get_order(order_id, strict=True) or order
        return _refuse(fresh, "refund_in_progress")

    audit.record("payment.refund_requested", actor=actor, subject=_subject(order),
                 detail={"order_id": order_id, "amount": order.get("amount"),
                         "currency": order.get("currency"), "tier_id": order.get("tier_id"),
                         "source": "admin"})

    transaction_id = resolve_transaction(order, provider)
    if provider.name == "stripe" and not transaction_id:
        logger.error("[payment] refund cannot locate the channel transaction")
    try:
        result = payment.accept_refund(provider, provider.refund(order, transaction_id, amount))
    except payment.PaymentError as exc:
        result = payment.ProviderRefund(payment.REFUND_FAILED, reason=exc.reason)
    except Exception:
        logger.error("[payment] refund request failed")
        result = payment.ProviderRefund(payment.REFUND_FAILED, reason="provider_unavailable")

    if result.status == payment.REFUND_SUCCEEDED:
        if not store.resolve_order_refund(order_id, refunded=True):
            # 认领与结论之间订单被改动过（不该发生）：不静默，明确报警。
            logger.error("[payment] refund concluded on an order that is no longer refunding")
            audit.record("payment.refund_inconsistent", ok=False, subject=_subject(order),
                         detail={"order_id": order_id, "reason": "state_changed",
                                 "source": "admin"})
            return _outcome(STATUS_FAILED, "state_changed", order, result.refund_id)
        revoked = _revoke_entitlement(order)
        audit.record("payment.refunded", actor=actor, subject=_subject(order),
                     detail={"order_id": order_id, "amount": order.get("amount"),
                             "currency": order.get("currency"), "tier_id": order.get("tier_id"),
                             "status": "refunded", "result": result.refund_id,
                             "source": "admin"})
        # ``revoked`` 只表示「Seed 绑定被冻结」：用户手里可能还有别的有效权益
        # （例如从未用过的注册试用），此时绑定不会被冻结，这是正确的结果，不是失败。
        return _outcome(STATUS_REFUNDED, "", store.get_order(order_id, strict=True) or order,
                        result.refund_id, revoked)

    if result.status == payment.REFUND_PENDING:
        # 渠道已受理但未确认：停在 refunding（权益已停），等渠道的结论。
        audit.record("payment.refund_pending", actor=actor, subject=_subject(order),
                     detail={"order_id": order_id, "amount": order.get("amount"),
                             "reason": result.reason or "provider_pending", "source": "admin"})
        return _outcome(STATUS_PENDING, result.reason or "provider_pending",
                        store.get_order(order_id, strict=True) or order, result.refund_id)

    # 渠道拒绝 / 请求失败：把权益还给用户（refunding -> paid）。
    reverted = store.resolve_order_refund(order_id, refunded=False)
    if not reverted:
        logger.error("[payment] refund rollback failed; order left in refunding")
    audit.record("payment.refund_failed", ok=False, actor=actor, subject=_subject(order),
                 detail={"order_id": order_id, "amount": order.get("amount"),
                         "reason": result.reason or "provider_rejected",
                         "outcome": "reverted" if reverted else "stuck_refunding",
                         "source": "admin"})
    return _outcome(STATUS_FAILED, result.reason or "provider_rejected",
                    store.get_order(order_id, strict=True) or order, result.refund_id)
