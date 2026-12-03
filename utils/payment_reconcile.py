"""对账兜底：主动查询 ``pending`` 订单在渠道侧的真实状态。

回调会丢、会延迟、会重复。只依赖回调的代价是：**用户付了钱、回调丢了，订单永远停在
pending，套餐永远不开，而且没有任何人会知道。** 本模块让渠道侧的「真实收款状态」
成为第二个真相源：

  - 渠道回答已付款 → 走**同一条**结算与分配路径（``gateway.saas._fulfil_order``），
    金额 / 币种 / 流水号归属仍然逐条比对（``payment.validate_callback``）——
    这里不重写任何结算逻辑，也不新增任何「凭查询结果直接置 paid」的旁路；
  - 渠道明确回答未付款、且订单已超时 → 原子地置 ``expired``（``store.expire_order``
    是比较并交换，抢不过回调时自动放弃）；
  - 查不到 / 查不动 / 回答看不懂 → 订单保持原样，只记日志。**「未知」不是「未付款」**，
    把一次网络抖动当成未付款会把一张付过钱的单作废；
  - 已经作废的单后来又出现了渠道付款 → 记审计 + 告警，**不自动结算**（见
    :func:`_check_closed_orders`）：钱要救回来，但终态不能自己撤销，由运营者决定。

并发：回调与自动对账均提交 VerifiedPaymentReceipt，经同一个事务保存款项、
唯一流水索引与事件时间窗口，再显式交付对应档位 Seat。没有可信时间时只保存款项。
人工补单仍保留独立的已审计兼容入口，不把运营者确认冒称为渠道成功时间。
"""
from __future__ import annotations

import time
from typing import Any, Dict, Optional

import utils.audit as audit
import utils.configs as configs
import utils.payment as payment
import utils.plans as plans
import utils.store as store
from utils.Logger import logger

# 单轮扫描处理的订单上限（防止一次积压把一轮拖成几十分钟）。
_DEFAULT_BATCH = 50
_MAX_BATCH = 500

# 已作废订单的回看窗口（秒）：作废依据的是「查询那一刻渠道说未付款」的快照，用户在那
# 之后仍可能完成支付。超过这个窗口的终态单不再反复去问渠道，避免每轮都打一遍渠道。
_CLOSED_LOOKBACK = 7 * 86400

# 告警去重窗口：同一张单的同一个原因只记一条审计。对账 5 分钟一轮，不去重的话一张
# 卡住的异常单一天能写 288 条，审计库就没法看了（日志可以重复，审计不行）。
_ALERT_DEDUPE_SCAN = 500


def _default_fulfil(order_id: str, *, receipt=None, now=None) -> Dict[str, Any]:
    """延迟导入：``utils`` 不依赖 ``gateway``，但结算路径只有一处（不复制它）。"""
    from gateway.saas import _fulfil_order
    return _fulfil_order(order_id, receipt=receipt, now=now)


def _default_close(order_id: str) -> bool:
    """结算不了的单（套餐已下架）由网关侧统一处置，同样只保留一份实现。"""
    from gateway.saas import _unfulfillable
    return _unfulfillable(order_id)


def _batch(value: Any) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        return _DEFAULT_BATCH
    return max(1, min(value, _MAX_BATCH))


def _alerted(events) -> set:
    """本轮之前已经记过告警的 ``(order_id, reason)`` 集合，用于告警去重。"""
    seen = set()
    for event in events:
        if not event.get("action", "").startswith("payment."):
            continue
        detail = event.get("detail") or {}
        if detail.get("order_id") and detail.get("reason"):
            seen.add((detail["order_id"], detail["reason"]))
    return seen


def reconcile_pending_orders(now: Optional[int] = None, *, limit: Optional[int] = None,
                             fulfil=None, close_unfulfillable=None) -> Dict[str, Any]:
    """扫描超时未结清的订单，用渠道的真实状态校正本地。

    返回本轮计数：``checked / confirmed / settled / expired / unpaid / unknown /
    anomaly / errors / skipped``。任何单张订单的失败都不中断整轮扫描。

    ``fulfil(order_id, *, receipt, now)`` 注入的是可信事实结算与交付入口，默认
    走 :func:`gateway.saas._fulfil_order`。实现必须原样传递 receipt，不得用 now
    替代其缺失的 paid_at；now 只用于当前状态与未来时间校验。
    """
    now = int(time.time()) if now is None else int(now)
    fulfil = fulfil or _default_fulfil
    close_unfulfillable = close_unfulfillable or _default_close
    grace = max(0, int(getattr(configs, "payment_reconcile_grace_seconds", 300)))
    ttl = max(0, int(getattr(configs, "order_pending_ttl", 1800)))
    limit = _batch(configs.payment_reconcile_batch if limit is None else limit)

    summary = {"checked": 0, "confirmed": 0, "settled": 0, "expired": 0, "unpaid": 0,
               "unknown": 0, "anomaly": 0, "errors": 0, "skipped": 0}
    try:
        pending = store.list_pending_orders(limit=limit, strict=True)
        from utils import payment_store
        pending += payment_store.list_time_pending_orders(limit=limit)
    except store.StoreError:
        # 读不到订单表 → 「没有待对账的单」这个结论不成立，必须显式暴露。
        logger.error("[payment] reconcile scan unavailable")
        summary["errors"] += 1
        audit.record("payment.reconcile_run", ok=False,
                     detail={"source": "reconcile", "reason": "scan_unavailable"})
        return summary
    alerted = _alerted(audit.recent(_ALERT_DEDUPE_SCAN))

    for order in pending:
        order_id = str(order.get("order_id") or "").strip()
        if not order_id:
            continue
        try:
            created = int(order.get("created_at") or 0)
        except (TypeError, ValueError):
            created = 0
        if not created:
            # 没有创建时间就算不出年龄：既不该据此判定「已超时」（会把一张可能刚付过
            # 钱的单作废），也不该把它当成新单去查。跳过，订单保持原样。
            summary["skipped"] += 1
            continue
        age = now - created
        if age < grace:
            # 回调还在正常往返窗口内，过早查询只会在渠道侧看到「未付款」。
            summary["skipped"] += 1
            continue
        provider_name = str(order.get("payment_provider") or "").strip()
        provider = payment.get_provider(provider_name) if provider_name else None
        if provider is None or getattr(provider, "is_mock", False):
            # 没有渠道快照（历史单）/ 渠道已停用 / 演示渠道：查不了，订单保持原样。
            summary["skipped"] += 1
            continue

        summary["checked"] += 1
        try:
            result = payment.accept_query(provider, provider.query(order))
        except payment.PaymentError as exc:
            summary["anomaly"] += 1
            _alert(alerted, summary, order, order_id, exc.reason, log="reconcile query rejected")
            continue
        except Exception:
            # 单张单查不动不影响其余订单；异常原文可能含渠道回包，不落日志。
            summary["errors"] += 1
            logger.error("[payment] reconcile query failed")
            continue

        if result.state == payment.QUERY_UNKNOWN:
            summary["unknown"] += 1
            continue

        if result.state == payment.QUERY_UNPAID:
            if age <= ttl:
                summary["unpaid"] += 1
                continue
            try:
                expired = store.expire_order(order_id)
            except store.StoreError:
                summary["errors"] += 1
                continue
            if not expired:
                # 扫描期间回调把它结算掉了 —— 正确的结果，不是错误。
                summary["skipped"] += 1
                continue
            summary["expired"] += 1
            audit.record("payment.order_expired", subject=audit.subject_id(order.get("email") or ""),
                         detail={"order_id": order_id, "reason": "unpaid_timeout",
                                 "status": "expired", "source": "reconcile"})
            continue

        # ---- 渠道声称已付款：仍然要走完整的服务端校验 --------------------------
        try:
            validated = payment.validate_callback(provider, result.callback, bind_transaction=False)
            receipt = payment.verified_receipt(provider, result.callback)
        except payment.PaymentError as exc:
            # 金额 / 币种 / 流水号不符：要么渠道对账错乱，要么有人在对账接口上做手脚。
            # 不结算、不作废，交给人处理。
            summary["anomaly"] += 1
            _alert(alerted, summary, order, order_id, exc.reason,
                   log="reconcile found a payment that does not match the order")
            continue
        except store.StoreError:
            summary["errors"] += 1
            continue

        summary["confirmed"] += 1
        try:
            receipt = payment.reconcile_receipt_time(
                receipt, result.callback.time_evidence_id, now=now)
            outcome = fulfil(order_id, receipt=receipt, now=now)
        except payment.PaymentError as exc:
            summary['anomaly'] += 1
            _alert(alerted, summary, order, order_id, exc.reason, log='reconcile receipt rejected')
            continue
        except store.StoreError:
            logger.error("[payment] reconcile settlement unavailable")
            summary["errors"] += 1
            continue
        if not outcome.get("paid"):
            # 结算没能落库：套餐可能已下架（重投一万次也没用）或数据层故障。
            if close_unfulfillable(order_id):
                summary["anomaly"] += 1
                _alert(alerted, summary, order, order_id, "plan_delisted",
                       log="paid order for a delisted plan needs manual handling",
                       action="payment.unfulfillable")
            else:
                summary["errors"] += 1
            continue
        if outcome.get("settled"):
            summary["settled"] += 1
            audit.record("payment.settled", subject=audit.subject_id(order.get("email") or ""),
                         detail={"order_id": order_id, "amount": validated.get("amount"),
                                 "currency": validated.get("currency"),
                                 "tier_id": validated.get("tier_id"), "source": "reconcile"})

    _check_closed_orders(now, limit, summary, alerted)
    _record_run(summary)
    return summary


def _alert(alerted: set, summary: Dict[str, Any], order: Dict[str, Any], order_id: str,
           reason: str, *, log: str, action: str = "payment.reconcile_anomaly") -> None:
    """记一条异常：日志每次都写，审计只写第一次（同一张单同一个原因）。

    日志是给人看的流水，重复无害；审计是给人查的账目，一天 288 条同一张单的重复记录
    会把真正的新信息埋掉。去重不改变「异常被发现了」这个事实，只让它在审计里保持
    一条 —— 运营者处理完之后，新的原因仍然会记新的记录。
    """
    logger.error(f"[payment] {log}")
    key = (order_id, reason)
    if key in alerted:
        return
    alerted.add(key)
    audit.record(action, ok=False, subject=audit.subject_id(order.get("email") or ""),
                 detail={"order_id": order_id, "reason": reason, "source": "reconcile"})


def _check_closed_orders(now: int, limit: int, summary: Dict[str, Any], alerted: set) -> None:
    """作废**之后**才收到的钱：问一次渠道，问到了就告警（不自动结算）。

    对账把订单作废依据的是「那一刻渠道说未付款」的快照。用户完全可能在那之后完成支付
    （支付页没关、渠道没关单）：此时回调会因为订单已是终态被拒，钱收了、服务没开。
    自动把它救回来会削弱「终态」语义，因此这里只做一件事 —— **让这件事被看见**：
    运营者可以在渠道后台核实后用管理台的补单入口救回（补单能重开已作废的单，条件正是
    渠道已经证明这笔钱到账）。
    """
    provider_cache: Dict[str, Any] = {}
    try:
        closed = store.list_closed_orders(now - _CLOSED_LOOKBACK, limit=limit, strict=True)
    except store.StoreError:
        summary["errors"] += 1
        return
    for order in closed:
        order_id = str(order.get("order_id") or "").strip()
        if not order_id:
            continue
        provider_name = str(order.get("payment_provider") or "").strip()
        if not provider_name:
            continue
        if provider_name not in provider_cache:
            provider_cache[provider_name] = payment.get_provider(provider_name)
        provider = provider_cache[provider_name]
        if provider is None or getattr(provider, "is_mock", False):
            continue
        try:
            result = payment.accept_query(provider, provider.query(order))
        except Exception:
            summary["errors"] += 1
            continue
        if result.state != payment.QUERY_PAID:
            continue
        summary["anomaly"] += 1
        _alert(alerted, summary, order, order_id, "paid_but_closed",
               log="a closed order reports a channel payment that needs manual handling")


def _record_run(summary: Dict[str, Any]) -> None:
    """记一行运行摘要。

    每次运行都写审计会把审计库淹掉（5 分钟一轮 = 288 条/天），所以只在**这一轮真的
    改变了什么**时落一条；无事发生的轮次只进应用日志，作为心跳。
    """
    changed = summary["settled"] + summary["expired"] + summary["anomaly"] + summary["errors"]
    logger.info(f"[payment] reconcile run: {summary}")
    if not changed:
        return
    audit.record("payment.reconcile_run",
                 detail={"source": "reconcile", "count": summary["checked"],
                         "outcome": ";".join(f"{key}={summary[key]}" for key in
                                             ("settled", "expired", "anomaly", "errors",
                                              "unknown", "skipped"))})


def manual_fulfil(order_id: str, *, operator_confirmed: bool = False,
                  actor: str = "operator", fulfil=None) -> Dict[str, Any]:
    """手工补单：把一张 ``pending`` 单落到权益上（已作废的单需要渠道证明）。

    存在的理由是「钱确实到了，但本地没有任何支付事实」（渠道查不动、单太老、回调丢了
    且对账也取不回来）。两条路径刻意分开，并在审计里留下不同痕迹：

      - 渠道能证明已付款 → 走 :func:`payment.validate_callback` 的正常校验与结算，
        审计 ``reason=channel_verified``；
      - 渠道证明不了 → 只有运营者显式确认（``operator_confirmed``）才允许结算，审计
        ``reason=operator_override``。**运营者的断言与渠道的断言永远分得清** —— 这正是
        人工改库做不到的事。

    已作废（``expired`` / ``failed``）的单是第三种：只有拿到渠道的付款事实才允许重开。
    理由是作废依据的是「那一刻渠道说未付款」的快照，之后到账的钱是真的；而没有渠道
    事实的单重开，等于把「作废」变成一个可以随手撤销的摆设。

    返回 ``{"status": "settled"|"refused"|"failed", "reason", "verified", "order"}``。
    """
    fulfil = fulfil or _default_fulfil
    order = store.get_order(order_id, strict=True)
    if not order:
        return {"status": "refused", "reason": "unknown_order", "verified": False, "order": {}}
    status = (order.get("status") or "").lower()
    if status == "paid":
        return {"status": "refused", "reason": "already_paid", "verified": False, "order": order}
    if status == "refunding":
        return {"status": "refused", "reason": "refund_in_progress", "verified": False, "order": order}
    if status == "refunded":
        return {"status": "refused", "reason": "already_refunded", "verified": False, "order": order}
    closed = status in ("expired", "failed")
    if status != "pending" and not closed:
        return {"status": "refused", "reason": "order_not_pending", "verified": False, "order": order}
    if not plans.plan_detail(order.get("tier_id") or ""):
        # 套餐已下架：settle_order 也解析不出时长，补单只会失败。让运营者去退款。
        return {"status": "refused", "reason": "plan_unavailable", "verified": False, "order": order}
    if not operator_confirmed:
        return {"status": "refused", "reason": "confirmation_required", "verified": False, "order": order}

    # 渠道事实：能取到就用，取不到不阻断（运营者确认的路径本来就是为「取不到」准备的）。
    callback = None
    provider_name = str(order.get("payment_provider") or "").strip()
    provider = payment.get_provider(provider_name) if provider_name else None
    if provider is not None and not getattr(provider, "is_mock", False):
        try:
            result = payment.accept_query(provider, provider.query(order))
        except Exception:
            result = payment.ProviderQuery(payment.QUERY_UNKNOWN)
        if result.state == payment.QUERY_PAID:
            callback = result.callback
        elif result.state == payment.QUERY_UNPAID:
            # 渠道明确说没收到钱，运营者的「已确认」不足以覆盖它。
            return {"status": "refused", "reason": "channel_unpaid", "verified": False, "order": order}

    verified = False
    if closed:
        if callback is None:
            return {"status": "refused", "reason": "channel_unverified",
                    "verified": False, "order": order}
        # 先重开再校验：``validate_callback`` 只接受 pending / paid（那是回调守卫的
        # 核心语义），对作废单的校验只能发生在状态回到 pending 之后。校验不通过就原样
        # 退回终态 —— 这一步是「重开」不是「放行」。
        if not store.reopen_order(order_id):
            return {"status": "refused", "reason": "order_not_pending",
                    "verified": False, "order": store.get_order(order_id, strict=True) or order}
        verified = True
        try:
            payment.validate_callback(provider, callback)
        except payment.PaymentError as exc:
            if not store.expire_order(order_id):
                logger.error("[payment] manual fulfil could not restore the closed state")
            logger.error("[payment] manual fulfil blocked by a mismatching channel payment")
            audit.record("payment.reconcile_anomaly", ok=False, actor=actor,
                         subject=audit.subject_id(order.get("email") or ""),
                         detail={"order_id": order_id, "reason": exc.reason, "source": "manual"})
            return {"status": "refused", "reason": exc.reason, "verified": False,
                    "order": store.get_order(order_id, strict=True) or order}
        except store.StoreError:
            return {"status": "failed", "reason": "store_error", "verified": True, "order": order}
        payment.record_settled_transaction(order_id, callback)
        audit.record("payment.order_reopened", actor=actor,
                     subject=audit.subject_id(order.get("email") or ""),
                     detail={"order_id": order_id, "reason": "channel_verified",
                             "status": status, "source": "manual"})
    elif callback is not None:
        try:
            payment.validate_callback(provider, callback)
        except payment.PaymentError as exc:
            # 渠道说付了、金额却对不上：这不是「补单」，是对账异常。不结算。
            logger.error("[payment] manual fulfil blocked by a mismatching channel payment")
            audit.record("payment.reconcile_anomaly", ok=False, actor=actor,
                         subject=audit.subject_id(order.get("email") or ""),
                         detail={"order_id": order_id, "reason": exc.reason,
                                 "source": "manual"})
            return {"status": "refused", "reason": exc.reason, "verified": False, "order": order}
        except store.StoreError:
            return {"status": "failed", "reason": "store_error", "verified": False, "order": order}
        payment.record_settled_transaction(order_id, callback)
        verified = True

    try:
        outcome = fulfil(order_id)
    except store.StoreError:
        return {"status": "failed", "reason": "store_error", "verified": verified, "order": order}
    fresh = store.get_order(order_id, strict=True) or order
    if not outcome.get("paid"):
        return {"status": "failed", "reason": "not_settled", "verified": verified, "order": fresh}
    audit.record("payment.manual_fulfil", actor=actor, subject=audit.subject_id(order.get("email") or ""),
                 detail={"order_id": order_id, "amount": order.get("amount"),
                         "currency": order.get("currency"), "tier_id": order.get("tier_id"),
                         "reason": "channel_verified" if verified else "operator_override",
                         "source": "manual"})
    return {"status": "settled", "reason": "channel_verified" if verified else "operator_override",
            "verified": verified, "order": fresh}


def reconcile_job() -> Dict[str, Any]:
    """定时任务入口（APScheduler 调用）：失败只记日志，绝不向外抛。"""
    try:
        return reconcile_pending_orders()
    except Exception:
        logger.error("[payment] reconcile job failed")
        return {}


def register_scheduler_job() -> bool:
    """把对账挂到应用启动时就绪的 AsyncIOScheduler 上；返回是否挂上。

    复用 ``api.chat2api`` 里那一个 scheduler（不新起线程池）：与号池刷新、seed 到期
    回收等既有定时任务共享同一套 max_instances / coalesce 语义。
    """
    if not configs.payment_reconcile_enabled:
        logger.info("[payment] reconcile scheduler disabled by configuration")
        return False
    try:
        from api.chat2api import scheduler  # 延迟导入：避免 utils → api 的循环依赖
        scheduler.add_job(
            id="payment_reconcile", func=reconcile_job, trigger="interval",
            seconds=max(30, int(configs.payment_reconcile_interval_seconds)),
            max_instances=1, coalesce=True, replace_existing=True,
        )
    except Exception:
        logger.error("[payment] reconcile scheduler registration failed")
        return False
    logger.info("[payment] reconcile scheduler registered")
    return True


def main() -> int:
    """命令行 / cron 入口：``python -m utils.payment_reconcile``。"""
    summary = reconcile_job()
    print(summary)
    return 0 if not summary.get("errors") else 1


if __name__ == "__main__":  # pragma: no cover - 运维入口
    raise SystemExit(main())
