"""SaaS 用户侧页面路由（本轮：前端 8 页 + 核心链路最小联动）。

页面：
  ``/store``      超市选购（三列点选 + 实时报价）
  ``/checkout``   结算确认（易支付 / Stripe / 本地 mock）
  ``/dashboard``  登录后的控制台（套餐入口卡片 + 空态购买入口）
  ``/wallet``     套餐与订单（兼容旧地址）
  ``/usage``      使用记录
  ``/settings``   账户设置（设备 / 改密 / 注销）

动作：
  ``POST /api/checkout``  下单 → 支付网关 → 验签回调结算
  ``POST /api/redeem``    兑换码（占位）
  ``POST /api/password``  修改密码

登录态 / CSRF 复用 ``gateway.user``；套餐目录见 ``utils.plans``。

页面侧未登录 → 303 ``/signin``（而非 JSON 401）；金额与支付方式在服务端校验。
"""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
import hmac
import json
import secrets as pysecrets
import time
from typing import Optional
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse, JSONResponse

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import app, templates
from gateway import website_assets  # Register public theme before the catch-all.
import utils.audit as audit
import utils.communications as communications
import utils.configs as configs
import utils.entitlements as entitlements
import utils.entitlement_store as entitlement_store
import utils.payment as payment
import utils.plans as plans
import utils.ratelimit as ratelimit
import utils.seed_lifecycle as seed_lifecycle
import utils.seat_store as seat_store
import utils.store as store
import utils.trials as trials
from utils import benefits_view
from utils import test_access
import utils.usage as usage
from utils.Logger import logger
from utils.seed_lifecycle import LifecycleDenied
from gateway.user import (
    _current_email,
    _session_secret,
    _render_with_csrf,
    _set_session_cookies,
    _signin_email_key,
    _verify_csrf,
    hash_password,
    page_auth,
    settings_context,
    verify_password,
)

# 结算曾经的进程内锁（``_SETTLE_LOCK``）与自算到期时间（``_grant_expiry``）已移除。
# 「读当前到期时间 → 加时长 → 写回」这个累加现在由 ``store.settle_order`` 在单个
# ``BEGIN IMMEDIATE`` 事务里完成，跨连接、跨进程都成立；进程内锁只能保护同一个
# 进程，多 worker 部署下等于没有锁。详见 :func:`_settle_order`。
#
# 支付成功之后的账号分配见 :func:`_fulfil_order`：``paid`` 只是「付过钱」，
# 不等于「能聊天」，两者必须分开显示。


# --------------------------------------------------------------------- helpers

def _fmt_date(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _user_seed(email: str) -> str:
    row = store.get_user_auth(email) or {}
    return row.get("seed") or ""


def _page_auth(request: Request):
    """页面侧登录校验：实现已移到 :func:`gateway.user.page_auth`。

    挪走的原因是 ``/account`` 也属于页面（它曾经直接用 ``_current_email``，会话一过期
    就给浏览器一屏 ``{"detail":"未登录"}``，与「删掉 cookie 后开 Dashboard 干净跳
    /signin」的口径不一致）。页面侧的口径只有一份，放在会话所在的模块里。
    """
    return page_auth(request)


def _sub_expiry(order: dict) -> Optional[int]:
    """Share entitlement windows; unverified payment time never becomes a date."""
    from utils.entitlements import _order_window
    window = _order_window(order)
    return window[2] if window else None


def _user_subscriptions(email: str, strict: bool = False) -> list:
    """One card per stable paid tier; never clone the legacy chat binding.

    Configured Chat hosts use formal Seat projections without writing the
    ledger. Legacy deployments bootstrap unlinked orders but never allocate a
    Seat here; their single seed route keeps its existing highest-tier policy.
    """
    from gateway.subscriptions import format_entitlement_time
    now = int(time.time())
    formal_chat = bool(configs.chat_hosts)
    orders = store.list_orders(email=email, strict=True)
    try:
        with closing(store._connect()) as conn:
            linked = {r[0] for r in conn.execute(
                'SELECT l.order_id FROM entitlement_orders l JOIN user_entitlements e '
                'ON e.entitlement_id=l.entitlement_id JOIN user_auth a ON a.user_id=e.user_id '
                'WHERE a.email=?', (email,))}
        unlinked = [o for o in orders if o.get('status') == 'paid'
                    and o['order_id'] not in linked and entitlements._order_window(o)]
        result = (entitlement_store.sync_user_entitlements(email, now) if unlinked and not formal_chat
                  else entitlement_store.list_user_entitlements(email, now))
        with closing(store._connect()) as conn:
            binding = conn.execute(
                'SELECT a.status,u.status,u.plan_type,c.plan_type,c.status,c.account_id '
                'FROM user_auth a JOIN users u ON u.seed=a.seed '
                'JOIN accounts c ON c.token=u.current_account WHERE a.email=? '
                'AND (SELECT COUNT(*) FROM user_auth x WHERE x.seed=a.seed)=1', (email,)).fetchone()
            formal_seats = {}
            retained_sources = {}
            if formal_chat:
                for item in result['entitlements']:
                    eid = item['entitlement_id']
                    seat = seat_store.get(conn, eid)
                    formal_seats[eid] = seat
                    if seat:
                        retained_sources[eid] = seat_store.reservation_source(
                            conn, seat, email, item['tier'], now)
    except (sqlite3.Error, ValueError, TypeError) as exc:
        raise store.StoreError('Entitlement projection unavailable') from exc
    effective_tier = None if formal_chat else entitlements.effective_tier_for_email(email, now)
    order_map = {o['order_id']: o for o in orders}
    subs = []
    for entitlement in result['entitlements']:
        order = order_map.get(entitlement['source_order_id'])
        if not order:
            # Refunded sources remain visible in the order history, never as chat access.
            continue
        detail = plans.order_detail(order)
        if detail:
            card = {'plan_id': detail['id'], 'kicker': _order_plan_label(order), 'name': detail['name'],
                    'desc': detail['desc'], 'price': detail['price'],
                    'renew_url': _retry_url(order)}
        else:
            legacy = _legacy_card(order)
            if not legacy:
                continue
            _, card = legacy
        tier = entitlement['tier']
        expires = entitlement['expires_at']
        healthy = bool(expires and expires > now and entitlement['status'] != 'revoked')
        if formal_chat:
            # The same read-only projection authorizes the per-tier host
            # exchange. Looking at a page must never allocate/reconcile Seats.
            serviceable = healthy and entitlement['status'] == 'active'
            seat = formal_seats.get(entitlement['entitlement_id'])
            service_unavailable = bool(healthy and not serviceable and seat and not seat.released)
            retained_order = order_map.get(retained_sources.get(entitlement['entitlement_id']))
        else:
            # Unconfigured legacy deployments still have one highest-tier seed
            # route. Never advertise that route as two independent entrances.
            serviceable = bool(healthy and binding and binding[:2] == ('active', 'active')
                               and binding[2] == binding[3] == tier == effective_tier and binding[4] == 'healthy'
                               and not result['conflicts'])
            service_unavailable = False
            retained_order = order if binding and binding[2] == binding[3] == tier else None
        holding_until = 0
        if not healthy and retained_order:
            window = entitlements._order_window(retained_order)
            paid = [o for o in orders if o.get('status') == 'paid']
            days = seed_lifecycle._period_days(retained_order, window[1], window[2], paid)
            until = window[2] + seed_lifecycle.retention_days(days) * 86400
            if now < until:
                holding_until = until
        subs.append({**card, 'holding': bool(holding_until),
                     'holding_until': format_entitlement_time(holding_until) if holding_until else '',
                     'paid_at': format_entitlement_time(order.get('verified_paid_at')),
                     'service_start_at': format_entitlement_time(order.get('service_start_at')),
                     'entitlement_id': entitlement['entitlement_id'], 'tier': tier,
                     'tier_label': plans.TIER_LABEL[tier], 'healthy': healthy,
                     'entry_url': f"/chat/enter/{entitlement['entitlement_id']}" if formal_chat and serviceable else '',
                     'service_unavailable': service_unavailable,
                     'serviceable': serviceable, 'expires_at': format_entitlement_time(expires),
                     'days_left': max(0, (expires - now + 86399) // 86400),
                     'remaining_label': (f'{max(0, (expires - now + 86399) // 86400)} 天' if expires - now >= 86400 else
                                         f'{max(1, (expires - now + 3599) // 3600)} 小时' if expires - now >= 3600 else
                                         f'{max(1, (expires - now + 59) // 60)} 分钟'),
                     'status_text': ('套餐已过期 · 保留至 ' + format_entitlement_time(holding_until) if holding_until else
                                     '套餐已过期' if not healthy else
                                     '服务正常' if serviceable else
                                     '账号暂停使用' if entitlement['status'] == 'suspended' else
                                     '服务暂不可用' if service_unavailable else '已付款待开通')})
    return subs


def _legacy_card(order: dict) -> Optional[tuple]:
    """遗留裸档位订单 → ``(expires_ts, 卡片字段)``；不是遗留格式则 None。

    口径与 ``entitlements._order_window`` 的兜底保持一致（月卡 30 天）。
    """
    tier = (order.get("tier_id") or "").strip()
    if tier not in ("plus", "pro"):
        return None
    expires = order.get("expires_at")
    expires = int(expires) if expires else int(order.get("created_at") or 0) + 30 * 86400
    renew_plan = f"{tier}-shared-1m"
    return expires, {
        "plan_id": tier,
        "kicker": f"{plans.TIER_LABEL[tier]} · 旧版套餐",
        "name": f"ChatGPT {plans.TIER_LABEL[tier]} 队列",
        "desc": "早期套餐，按月计算有效期。续费请选择下方对应档位。",
        "price": "—",
        "renew_url": f"/checkout?plan={renew_plan}",
    }


def _order_rows(email: str, strict: bool = False, *, source=None) -> list:
    rows = []
    now = int(time.time())
    for o in (store.list_orders(email=email, strict=strict) if source is None else source):
        status = (o.get("status") or "").lower()
        if source is None and status == "pending" and now - int(o.get("created_at") or 0) > configs.order_pending_ttl:
            status = "expired"
        rows.append({
            "order_id": o.get("order_id") or "",
            "plan_id": o.get("tier_id") or "",
            "plan_label": _order_plan_label(o),
            "amount": o.get("amount") or "0",
            "status_text": {
                "paid": "已支付", "pending": "待支付", "failed": "失败", "expired": "已过期",
                # 退款是用户侧也要看得见的状态：refunding 期间服务已停（权益只认 paid），
                # 不写出来的话用户会以为「付过钱的套餐怎么没了」。
                "refunding": "退款处理中", "refunded": "已退款",
            }.get(status, status or "—"),
            "created_at": _fmt_date(int(o.get("created_at") or 0)) if o.get("created_at") else "—",
        })
    return rows


_KIND_LABELS = {"conversation": "对话", "image": "图片生成", "audio": "语音"}
_USAGE_DAYS = 30


def _usage_rows(email: str, strict: bool = False) -> list:
    """Aggregate recent events by day and public kind label."""
    seed = _user_seed(email)
    since = int(time.time()) - _USAGE_DAYS * 86400
    groups = {}
    for event in usage.user_daily_usage(seed, since=since, strict=strict):
        kind = _KIND_LABELS.get(event.get("kind"), "其他")
        key = (event.get("date") or "—", kind)
        groups[key] = groups.get(key, 0) + int(event.get("count") or 0)
    return [
        {"at": date, "plan": kind, "sessions": count}
        for (date, kind), count in sorted(groups.items(), reverse=True)
    ]


# 分配失败原因 → 用户可读文案。原因是 ``utils.seed_lifecycle`` 定义的固定匿名代码，
# 不含账号、邮箱或异常原文，因此可以安全地经查询参数往返。
_ALLOCATION_MESSAGES = {
    "capacity_unconfigured": "当前套餐的账号容量尚未配置，请联系客服处理。",
    "capacity_exceeded": "当前套餐的账号已满，请稍后重试。",
    # 独享与「容量满」是两回事：这里不是名额用完，而是同档账号目前都有别的用户在
    # 使用，因此拿不到独占账号。旧文案借用了 capacity_exceeded 的「请稍后重试」，
    # 但用户重试多少次都改变不了「别人还在用」这个事实。
    "exclusive_conflict": "独享账号暂时不可用：同档账号正被其他用户占用。可稍后重试，或联系客服。",
    "account_unknown": "暂时没有可用账号，请稍后重试。",
    "account_not_healthy": "暂时没有可用账号，请稍后重试。",
    "no_healthy_candidate": "暂时没有可用账号，请稍后重试。",
    "cross_tier": "暂时没有同档可用账号，请稍后重试。",
    "auth_not_active": "账号状态异常，请联系客服处理。",
    "operator_seed": "账号状态异常，请联系客服处理。",
    "no_seed": "账号初始化未完成，请联系客服处理。",
    "no_entitlement": "订单权益尚未生效，请稍后重试。",
    "store_error": "系统繁忙，请稍后重试。",
}


def _allocation_message(reason: str) -> str:
    """把匿名失败代码翻成用户可读文案；未知代码退化到通用文案，不原样回显。"""
    return _ALLOCATION_MESSAGES.get(reason or "", "账号分配未完成，请稍后重试。")


def _seed_binding(email: str) -> dict:
    """该 email 的 Seed 当前绑定状态。

    ``store.get_user`` 在查不到行（含数据层故障）时返回 None，这里按「未绑定」处理。
    方向是 fail-closed：宁可在状态不明时显示一个可重试的「待分配」，也不能谎称
    服务已经可用、把用户送进一个必然失败的入口。
    """
    seed = _user_seed(email)
    if not seed:
        return {"bound": False, "seed": "", "account": "", "plan_type": "", "status": ""}
    row = store.get_user(seed) or {}
    account = row.get("current_account") or ""
    entitled_tier = entitlements.effective_tier_for_email(email)
    acct = store.get_account(account) if account else None
    serviceable = (
        bool(account) and row.get("status") == "active" and
        bool(entitled_tier) and row.get("plan_type") == entitled_tier and
        bool(acct) and acct.get("status") == "healthy" and
        acct.get("plan_type") == entitled_tier
    )
    return {
        "bound": serviceable,
        "seed": seed,
        "account": account,
        "plan_type": row.get("plan_type") or "",
        "status": row.get("status") or "",
    }


def _allocate_seed(email: str) -> tuple:
    """把已付费用户的 Seed 绑定到对应档次的健康账号，返回 ``(ok, reason)``。

    绑定逻辑完全复用 :func:`utils.seed_lifecycle.route_seed`：它在单个 SQLite 事务里
    读真实权益、优先复用原绑定、按容量与独享规则挑同档健康候选。这里不重复实现，
    也不试图绕过它的裁决。

    失败如实返回而不是吞成成功：付款事实已经落在订单上，绑定失败是一个**可以重试
    的后续步骤**，把它伪装成成功只会让用户对着一个进不去的入口反复点击。
    """
    seed = _user_seed(email)
    if not seed:
        return False, "no_seed"
    try:
        seed_lifecycle.route_seed(seed, configs.max_shared_seeds_per_account)
        return True, ""
    except LifecycleDenied as e:
        # reason 是固定匿名代码；不记录邮箱 / seed / 具体账号。
        logger.error("[saas] seed allocation denied")
        return False, e.reason
    except store.StoreError:
        # 注意：route_seed 的内存发布失败会在事务已提交之后抛 StoreError。
        # 此时数据库里的绑定其实已经写好，如实报失败 + 允许重试即可 ——
        # 重试是幂等的，会把内存条目按已持久化的状态重新发布。
        logger.error("[saas] seed allocation unavailable")
        return False, "store_error"


def _retry_fulfillment(email: str) -> tuple:
    """Deliver this user's pending formal tiers; retain pure legacy compatibility."""
    try:
        items = entitlement_store.list_user_entitlements(email)['entitlements']
        if not items:
            return _allocate_seed(email)
        current = [item for item in items if item['status'] in ('active', 'pending_activation')]
        if not current:
            return False, 'no_entitlement'
        for item in current:
            if item['status'] == 'pending_activation':
                # The Seat allocator preserves existing unhealthy bindings and
                # only chooses a new account for missing or released Seats.
                entitlement_store.activate_entitlement(email, item['entitlement_id'])
        delivered = {item['entitlement_id']: item for item in
                     entitlement_store.list_user_entitlements(email)['entitlements']}
        ok = all(delivered.get(item['entitlement_id'], {}).get('status') == 'active'
                 for item in current)
        return ok, '' if ok else 'no_healthy_candidate'
    except (store.StoreError, sqlite3.Error):
        logger.error('[saas] formal fulfillment retry unavailable')
        return False, 'store_error'


def _fulfil_order(order_id: str, *, receipt: payment.VerifiedPaymentReceipt | None = None,
                  now: Optional[int] = None) -> dict:
    """Commit verified money first, then explicitly deliver that paid tier's Seat.

    The receipt is supplied by a trusted provider adapter or local mock checkout.
    Administrator legacy overrides retain their existing separate audited path.
    """
    if receipt is None:
        return _legacy_fulfil_order(order_id)
    if receipt.order_id != order_id:
        raise payment.PaymentError('Payment order mismatch', 'receipt_mismatch')
    ts = int(time.time()) if now is None else int(now)
    settled = store.settle_verified_payment(receipt, now=ts)
    order = store.get_order(order_id, strict=True) or {}
    outcome = {'settled': settled, 'paid': order.get('status') == 'paid',
               'allocated': False, 'reason': ''}
    if not outcome['paid']:
        return outcome
    if order.get('expires_at') is None:
        outcome['reason'] = order.get('activation_status') or 'pending_time_verification'
        return outcome
    try:
        result = entitlement_store.list_user_entitlements(order.get('email') or '', now=ts)
        entitlement = next((item for item in result['entitlements']
                            if item['tier'] == order.get('snapshot_tier')), None)
        if entitlement:
            delivered = entitlement_store.activate_entitlement(
                order['email'], entitlement['entitlement_id'], now=ts)
            outcome['allocated'] = bool(delivered and delivered['status'] == 'active')
        outcome['reason'] = '' if outcome['allocated'] else 'no_healthy_candidate'
    except (store.StoreError, sqlite3.Error):
        logger.error('[saas] verified payment committed; formal Seat allocation unavailable')
        outcome['reason'] = 'store_error'
    if not outcome['allocated']:
        audit.record('payment.awaiting_allocation', ok=False,
                     subject=audit.subject_id(order.get('email') or ''),
                     detail={'order_id': order_id, 'reason': outcome['reason']})
    return outcome


def _legacy_fulfil_order(order_id: str) -> dict:
    """结算订单并分配账号，返回 ``{"settled", "paid", "allocated", "reason"}``。

    两段语义必须分开，这是本函数存在的全部理由：

      - **结算**（:func:`utils.store.settle_order`）是支付事实。一旦 ``paid`` 就永不
        回滚，重复回调不会重复延长有效期，数据层故障则抛 ``StoreError`` 让调用方
        决定是否让支付网关重投；
      - **分配**（:func:`_allocate_seed`）是付款之后的服务落地，可能因为容量未配置、
        没有同档健康账号或数据库故障而失败。

    分配失败**不得**抹掉付款事实，也不得重复延长有效期。因此这里先结算、再分配，
    分配结果只是返回值的一部分。每次重复回调都会顺带重试一次分配，用户的
    Dashboard 上另有显式的重试入口，待分配状态因此是可恢复的。
    """
    settled = store.settle_order(order_id)  # 数据层故障向上抛 StoreError
    order = store.get_order(order_id, strict=True) or {}
    paid = (order.get("status") or "") == "paid"
    outcome = {"settled": bool(settled), "paid": paid, "allocated": False, "reason": ""}
    if not paid:
        return outcome
    ok, reason = _allocate_seed(order.get("email") or "")
    outcome["allocated"] = ok
    outcome["reason"] = reason
    try:
        entitlement_store.sync_user_entitlements(order.get("email") or "")
    except (store.StoreError, sqlite3.Error):
        # The shadow identity must not turn an already committed payment into
        # a failed callback. Missing links retry on the next authenticated page.
        logger.error("[saas] entitlement identity sync unavailable after payment")
    if not ok:
        logger.error("[saas] paid order awaiting account allocation")
        # 失败原因不落库（不为它新增列），但**必须可检索**：运营台要能回答
        # 「这个人付了钱为什么还不能用」。记在这里而不是回调处理里 ——
        # 两条结算路径（mock 直结 / 渠道回调）都会走到这一步，只记回调路径
        # 会让本地联调与任何非回调结算的失败在运营台上完全不可见。
        audit.record("payment.awaiting_allocation", ok=False,
                     subject=audit.subject_id(order.get("email") or ""),
                     detail={"order_id": order_id, "reason": reason})
    return outcome


# --------------------------------------------------- 支付结果 / 订单详情（W5-A）

# ``orders.status`` 是数据层的状态集合。支付结果页只讲三态（§3.1），越界的取值
# 一律按「状态待确认」呈现 —— 未知状态不能被显示成「支付成功」，也不能被说成
# 「没有收到付款」：退款中/已退款的单**收过钱**，把它说成没付款是事实错误。
_PAYMENT_RESULT_STATE = {
    "paid": "success",
    "pending": "pending",
    "failed": "failed",
    "expired": "failed",
    "refunding": "refunding",
    "refunded": "refunded",
}
# 页面的标题与正文只来自这张固定表：state 是有界枚举，文案因此不会回显上游原文。
# 退款族与未知态的措辞刻意**不**给「重新支付」——已收款的单再引导一次下单，
# 是在诱导重复购买。
_RESULT_COPY = {
    "success": ("支付成功",
                "付款已经记在这张订单上，套餐即时生效。有效期按订单金额与周期一次性计足，到期不自动扣费。"),
    "pending": ("等待支付",
                "这张订单还没有收到付款确认。你可以继续完成支付；支付完成后回到本页刷新即可看到结果。"),
    "failed": ("支付未完成",
               "这张订单没有收到付款，权益尚未开通。可以按原套餐重新支付一次。"),
    "refunding": ("退款处理中",
                  "这笔订单正在退款处理中，暂时不能继续支付或重新下单。如需了解进度，请联系客服。"),
    "refunded": ("已退款",
                 "这笔订单已经退款，原订单不会再收款。需要这份套餐，请从超市重新选择。"),
    "unknown": ("订单状态待确认",
                "订单状态暂时无法确认。为避免重复付款，请勿继续支付或重新下单，并联系客服核对。"),
}
# 支付方式 → 用户可读文案。取不到就显示占位符，不把渠道内部标识回显给用户。
_METHOD_LABELS = {"alipay": "支付宝", "wxpay": "微信支付", "stripe": "Stripe",
                  "mock": "演示支付"}

_STATUS_TEXT = {
    "paid": "已支付", "pending": "待支付", "failed": "失败", "expired": "已过期",
    "refunding": "退款处理中", "refunded": "已退款",
}


def _money(value) -> str:
    """订单金额 → 页面文本：固定两位小数，带币种时由调用方拼接。"""
    try:
        return f"{float(str(value).strip()):.2f}"
    except (TypeError, ValueError):
        return str(value or "—")


def _paid_expires_at(order: dict) -> str:
    """已支付订单的有效期（``YYYY-MM-DD``）。

    ``expires_at`` 由结算时物化；历史数据缺这一列时按套餐天数兜底，算法与
    :func:`_sub_expiry` 保持一致 —— 同一张单在两个页面上显示的不能是两个日期。
    """
    expires = _sub_expiry(order)
    return _fmt_date(expires) if expires else "—"


def _duration_text(seconds: int) -> str:
    """剩余秒数 → ``"2 小时 05 分"`` 这类可读时长。"""
    seconds = max(0, int(seconds))
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours} 小时 {minutes:02d} 分" if hours else f"{minutes} 分"


def _support_url() -> str:
    """统一帮助入口；实际站外联系方式在帮助页发布。"""
    return "/help"


def _plan_label(tier_id: str) -> str:
    """套餐标签。下架套餐的旧订单仍要能显示成一行字，而不是空字符串。"""
    detail = plans.plan_detail(tier_id or "")
    return detail["kicker"] if detail else (plans.plan_short_label(tier_id or "") or "—")


def _order_plan_label(order: dict) -> str:
    detail = plans.order_detail(order)
    if detail:
        return f"{plans.TIER_LABEL[detail['tier']]} · {detail['sharing_label']} · {plans.DURATION_LABEL[detail['duration']]}"
    return _plan_label(order.get('tier_id') or '')


def _retry_url(order: dict) -> str:
    """失败/过期订单的「重新支付」落点。

    失败的订单不就地复活（``reopen_order`` 是运营补单用的，前置条件是渠道已证明收到
    钱），重新走一次结算页会按当前定价生成一张新单 —— 金额快照因此永远是干净的。
    """
    tier_id = (order.get("tier_id") or "").strip()
    detail = plans.plan_detail(tier_id)
    return '/checkout?' + urlencode({'plan': tier_id}) if detail and detail['listed'] else '/store'


def _order_for_page(request: Request, order_id: str):
    """页面侧取单：可见性规则各只写一次；拿到单就交给调用方渲染。

    三种失败给同一个 404 —— 「这个单号不存在」与「这个单号不是你的」必须不可区分，
    否则页面就成了一个「输入单号查别人买没买」的探测器。数据层故障另走 503：
    那是故障，不是「没有这张单」。缺单号（手工改地址栏）走 400，理由同 404。
    """
    email = _current_email(request)
    if not order_id:
        return "缺少订单号。请从套餐与订单列表进入，或联系客服。", None, 400
    try:
        # strict=True：把「查不到」与「数据库读不出来」分开，后者不能渲染成 404。
        order = store.get_order(order_id, strict=True)
    except store.StoreError:
        logger.error("[saas] order lookup unavailable")
        return "订单信息暂时无法读取，请稍后重试。若持续如此，请联系客服。", None, 503
    if not order or (order.get("email") or "") != email:
        return "没有找到这个订单。请确认订单号，或从套餐与订单列表进入。", None, 404
    return "", order, 200


def _payment_result_context(order: dict, now: Optional[int] = None) -> dict:
    """订单 → 支付结果页上下文（三态 + 恢复支付所需的全部数据）。

    「待支付」的可恢复性由 ``can_resume`` 决定，判据与钱包列表的超时口径同源
    （``configs.order_pending_ttl``）：超时的单再给一个「继续支付」按钮，等于把用户
    送去一个再也不会被回调结算的支付页。
    """
    now = int(time.time()) if now is None else int(now)
    status = (order.get("status") or "").lower()
    created = int(order.get("created_at") or 0)
    # 超时单在数据层仍是 pending（对账任务有自己的节奏），页面必须先把它呈现成
    # 已失效 —— 与 :func:`_order_rows`、结算页用的是同一条判断。
    if status == "pending" and now - created > configs.order_pending_ttl:
        status = "expired"
    state = _PAYMENT_RESULT_STATE.get(status, "unknown")
    title, description = _RESULT_COPY[state]
    if status == 'paid' and order.get('activation_status') in (
            'pending_time_verification', 'window_reconciliation_required'):
        title = '已收款，待核实开通'
        description = '付款已记录，付款时间或权益期限仍需核实。请勿重复付款，可携订单号联系客服。'
    elif status == 'paid' and order.get('activation_status') == 'pending':
        title = '已收款，等待开通'
        description = '付款已记录，套餐正在等待可用席位。可回 Dashboard 重试开通，或携订单号联系客服。'
    remaining = max(0, created + configs.order_pending_ttl - now) if status == "pending" else 0
    return {
        "order_id": order.get("order_id") or "",
        "state": state,
        "result_title": title,
        "result_description": description,
        "status_text": _STATUS_TEXT.get(status, "—"),
        "plan_label": _order_plan_label(order),
        "amount": _money(order.get("amount")),
        "currency": order.get("currency") or payment.expected_currency(),
        "method_text": _METHOD_LABELS.get((order.get("payment_method") or
            ("mock" if order.get("payment_provider") == "mock" else "")).strip(), "—"),
        "created_text": _fmt_date(created) if created else "—",
        "expires_text": _paid_expires_at(order),
        "can_resume": state == "pending" and remaining > 0,
        # 「重新下单」只给**确实没收到钱**的终态：退款族与未知态不走这条路。
        "can_reorder": state == "failed",
        "remaining_text": _duration_text(remaining),
        # JS 只做减法：起点由服务端给，页面停留时递减，归零后回一次服务端问状态。
        "remaining_seconds": remaining,
        "retry_url": _retry_url(order),
        "support_url": _support_url(),
        "detail_url": f"/orders/{order.get('order_id') or ''}",
    }


def _result_page(request: Request, order: Optional[dict], *, failure: str = "",
                 notice: str = "", status_code: int = 200):
    """支付结果页的唯一渲染出口。

    ``failure`` 是取单失败（订单读不出来），``notice`` 是一次动作没被接受（超时、
    渠道停用）。两者分开是因为它们要同时出现：订单能读出来、但「继续支付」被拒时，
    摘要照常显示，拒绝的原因单独说。
    """
    ctx = {"nav_active": "wallet", "error": failure, "notice": notice,
           "order_id": "", "state": "unknown",
           "result_title": _RESULT_COPY["unknown"][0],
           "result_description": _RESULT_COPY["unknown"][1],
           "support_url": _support_url(), "detail_url": "/wallet", "can_reorder": False}
    if order is not None:
        ctx.update(_payment_result_context(order))
    return _render_with_csrf(request, "payment_result.html", ctx, status_code=status_code)


def _order_detail_context(order: Optional[dict], failure: str, status_code: int) -> dict:
    """订单详情页上下文。六项信息（订单号 / 套餐 / 金额 / 时间 / 支付方式 / 状态）
    与打印、客服入口同在一份上下文里，错误态只是少了订单本身。"""
    if order is None:
        return {"nav_active": "wallet", "error": failure, "value": None,
                "order_id": "", "state": "unknown", "can_reorder": False,
                "result_title": _RESULT_COPY["unknown"][0],
                "result_description": _RESULT_COPY["unknown"][1],
                "support_url": _support_url(),
                "retry_url": "/store"}, status_code
    from gateway.subscriptions import format_entitlement_time
    result = _payment_result_context(order)
    return {
        **result,
        "nav_active": "wallet",
        "value": {
            "order_id": result["order_id"],
            "plan": result["plan_label"],
            "amount": f"{result['amount']} {result['currency']}",
            "created": result["created_text"],
            "paid": format_entitlement_time(order.get("verified_paid_at")),
            "service_start": format_entitlement_time(order.get("service_start_at")),
            "method": result["method_text"],
            "status": result["status_text"],
            "expires": result["expires_text"],
        },
    }, status_code


@app.get("/payment/result", response_class=HTMLResponse)
async def payment_result_page(request: Request, order_id: str = ""):
    """支付结果页（``INTERFACE_DESIGN.md`` §3.1）：成功 / 待支付 / 失败三态。

    「付款后必须有确定感的落点」——在此之前付款成功直接 303 到 Dashboard，
    待支付与失败两态没有任何落点，用户既不知道订单成没成，也没法接着付。

    取单与可见性规则见 :func:`_order_for_page`；两种 URL 形态（``?order_id=`` 与
    ``/payment/result/<订单号>``）都接受，渠道回跳与手工分享都能对上。
    """
    _, redirect = _page_auth(request)
    if redirect:
        return redirect
    failure, order, status_code = _order_for_page(request, order_id)
    return _result_page(request, order, failure=failure, status_code=status_code)


@app.get("/payment/result/{order_id}", response_class=HTMLResponse)
async def payment_result_path_page(request: Request, order_id: str):
    """``/payment/result/<订单号>``：与查询串形态同一份实现。"""
    return await payment_result_page(request, order_id)


@app.get("/orders/{order_id}", response_class=HTMLResponse)
async def order_detail_page(request: Request, order_id: str):
    """订单详情 / 凭证页（§3.3）：售后与对账的唯一依据，可打印。"""
    _, redirect = _page_auth(request)
    if redirect:
        return redirect
    failure, order, status_code = _order_for_page(request, order_id)
    ctx, status_code = _order_detail_context(order, failure, status_code)
    return _render_with_csrf(request, "order_detail.html", ctx, status_code=status_code)


async def product_http_error(request: Request, exc: StarletteHTTPException):
    """Give browser navigations a safe exit without changing API contracts."""
    path = request.url.path
    api_path = path.startswith(("/api/", "/backend-api/", "/public-api/", "/v1/", "/admin/api/"))
    if "text/html" not in request.headers.get("accept", "") or api_path:
        return await http_exception_handler(request, exc)
    response = _render_with_csrf(request, "http_error.html", {
        "error_code": exc.status_code,
        "error_title": "页面不存在" if exc.status_code == 404 else "暂时无法打开此页面",
    }, status_code=exc.status_code)
    for key, value in (exc.headers or {}).items():
        response.headers[key] = value
    return response


app.add_exception_handler(StarletteHTTPException, product_http_error)


@app.get("/help", response_class=HTMLResponse)
async def help_page(request: Request):
    """公开帮助页，无登录要求，不持有私人账号信息。"""
    return _render_with_csrf(
        request,
        "help.html",
        {"nav_active": "help", "public_guest": _page_auth(request)[1] is not None},
    )


@app.get("/api/user/support-context")
async def support_context(request: Request):
    """Only explicit user requests generate a private troubleshooting preview."""
    from utils.support_context import snapshot
    email = _current_email(request)
    try:
        value = snapshot(email)
    except store.StoreError:
        raise HTTPException(status_code=503, detail="排查信息暂时无法读取，请稍后重试") from None
    return JSONResponse(value, headers={"Cache-Control": "no-store"})


@app.post("/api/payment/resume")
async def api_payment_resume(request: Request):
    """继续支付一张待支付订单（§3.1 的关键行为）。

    这是聚合支付形态下「支付方式管理」的替代品：我们没有「卡」这个对象，
    但必须有「未完成的订单可以接着付」。``/payment/result`` 与 ``/orders/{id}``
    两个入口共用本函数，它们提交的是同一张订单号。

    渠道复用订单快照上记的那一个（见 :func:`utils.payment.provider_for_order`），
    不重新开单 —— 重新开单会让金额快照、渠道流水号与对账口径全部多出一份。
    """
    email = _current_email(request)
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    order_id = (form.get("order_id") or "").strip()
    order = store.get_order(order_id) if order_id else None
    if not order or (order.get("email") or "") != email:
        # 与页面侧同一口径：不存在与不属于你都返回 404，不泄漏他人订单的存在性。
        raise HTTPException(status_code=404, detail="订单不存在")

    blocked = _resume_error(order)
    if blocked:
        # 明确拒绝，而不是给一个点下去必然失败的按钮：超时单永远不会再被回调结算。
        return _result_page(request, order, notice=blocked)

    detail = plans.order_detail(order)
    if detail:
        try:
            seed_lifecycle.reserve_pending_order(order_id)
        except store.OrderCapacityError:
            return _result_page(request, order, notice="套餐或续费车型不兼容，请重新确认套餐。", status_code=409)
    else:
        return _result_page(request, order, notice="套餐已不可用，请联系客服。", status_code=409)

    try:
        provider = payment.provider_for_order(order)
    except payment.PaymentError as e:
        # 渠道或支付方式已停用：这张单没法再收钱了，只能重新下单。
        logger.warning(f"[saas] resume payment refused: {e.reason}")
        return _result_page(request, order,
                            notice="原支付方式已不可用，请重新下单。")

    try:
        begin = await run_in_threadpool(provider.begin, order)
    except payment.PaymentError as e:
        # 与下单路径同口径：渠道侧不可用就明确说出来，不把人送进一个必然失败的支付页。
        logger.error(f"[saas] resume payment unavailable: {e.reason}")
        return _result_page(request, order,
                            notice="支付渠道暂时不可用，请稍后重试。")

    if begin.get("auto_settle"):
        try:
            receipt = payment.mock_receipt(provider, order, now=int(time.time()))
            outcome = _fulfil_order(order_id, receipt=receipt)
        except (store.StoreError, payment.PaymentError):
            logger.error("[saas] resume settlement unavailable")
            return _result_page(request, order, status_code=503,
                                failure="系统繁忙，本次支付未能完成结算，请稍后重试。")
        if outcome.get("settled"):
            audit.record("payment.settled", subject=audit.subject_id(email), detail={
                "order_id": order_id, "amount": order.get("amount"),
                "currency": payment.expected_currency(), "tier_id": order.get("tier_id"),
                "source": "mock_resume",
            })
        # 结算已经在本地完成：落回结果页把「成没成」说清楚。
        return RedirectResponse(url=f"/payment/result?order_id={order_id}", status_code=303)

    # 真实渠道：``redirect_url`` 就是收银台。不回这里等于「继续支付」点了没反应 ——
    # 用户会被留在结果页反复点同一个按钮，而订单永远等不到付款。
    redirect_url = (begin.get("redirect_url") or "").strip()
    if redirect_url:
        return RedirectResponse(url=redirect_url, status_code=303)

    # 渠道没有同步收银台地址（异步回跳形态）：回到状态页等回调落库。
    return RedirectResponse(url=f"/payment/result?order_id={order_id}", status_code=303)


def _resume_error(order: dict) -> str:
    """这张单现在还能不能继续支付；不能则给出用户可读的原因。

    只有「未超时的待支付单」这一种情况返回空串。**已支付**的单也必须挡住：
    resume 的下游是 ``provider.begin``，在真实渠道那是一次真正的收款发起，
    对一张已经付过的单再调一次就是重复扣款。页面不展示入口不等于端点不可达 ——
    手工构造一个 POST 就能打到，所以判据必须落在服务端。
    """
    status = (order.get("status") or "").lower()
    if status == "paid":
        return "这张订单已经支付完成，无需再次付款。"
    if status == "pending" and int(time.time()) - int(order.get("created_at") or 0) > configs.order_pending_ttl:
        return "这张订单的支付时限已过，请重新下单。"
    if status != "pending":
        return "这张订单已经结束，请重新下单。"
    return ""


@app.post("/api/order/cancel")
async def api_order_cancel(request: Request):
    """取消一张待支付订单（§3.1 待支付态的次级操作）。

    ``pending → expired`` 用的是数据层现有的流转（与对账任务判定超时单同一个终态）：
    状态集合与 :func:`_order_rows`、对账、管理台的读法因此完全一致，不新增一个
    只有本页面认识的状态。取消之后这张单再也不会被回调结算 —— 这正是用户点它的意思，
    也让「未完成订单可以接着付」不会被一堆僵尸单撑大。
    """
    email = _current_email(request)
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    order_id = (form.get("order_id") or "").strip()
    order = store.get_order(order_id) if order_id else None
    if not order or (order.get("email") or "") != email:
        raise HTTPException(status_code=404, detail="订单不存在")
    if (order.get("status") or "").lower() == "pending":
        # CAS：与支付回调抢同一张单时，输的一方拿 False，这里不做任何补救 ——
        # 单已经被结算成 paid 的话，「取消」不能把它改回去。
        store.expire_order(order_id)
    return RedirectResponse(url=f"/payment/result?order_id={order_id}", status_code=303)


# ---------------------------------------------------------------------- 页面

# 超市页的默认预选档：没有任何（有效的）``?plan=`` 时的落地状态。
# 与 Dashboard 的「购买 Plus」入口指向同一档，保持历史默认体验不变。
_STORE_DEFAULT_PLAN = "plus-solo-1m"


def _plan_capacity(detail: dict, email: str = "") -> dict:
    seed = _user_seed(email) if email else ""
    return seed_lifecycle.capacity_check(detail["tier"], detail["density"], seed=seed,
                                         seat_count=detail['seat_count'])


def _checkout_intent(order_id: str, email: str, plan_id: str, expires_at: int) -> str:
    """Bind every commercial term to the preview without reserving capacity."""
    detail = plans.plan_detail(plan_id)
    payload = json.dumps(["checkout-v2", order_id, hashlib.sha256(email.encode()).hexdigest(),
                          plan_id, str(detail["price"]), payment.expected_currency(), int(expires_at),
                          detail['version'], detail['seat_count'], detail['days']],
                         separators=(",", ":"))
    signature = hmac.new(_session_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return payload.encode().hex() + "." + signature


def _verify_checkout_intent(raw: str, email: str, plan_id: str) -> str:
    try:
        if not isinstance(raw, str) or len(raw) > 8192:
            raise ValueError
        encoded, signature = raw.split(".", 1)
        payload = bytes.fromhex(encoded).decode()
        expected = hmac.new(_session_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        version, order_id, owner, intended_plan, price, currency, expires_at, catalog_version, seats, days = json.loads(payload)
        detail = plans.plan_detail(plan_id)
        if (not detail or not detail['listed'] or version != "checkout-v2" or owner != hashlib.sha256(email.encode()).hexdigest()
                or intended_plan != plan_id or price != str(detail["price"])
                or (catalog_version, seats, days) != (detail['version'], detail['seat_count'], detail['days'])
                or currency != payment.expected_currency() or int(expires_at) <= int(time.time())):
            raise ValueError
        if not isinstance(order_id, str) or len(order_id) != 28 or not order_id.startswith("ord_"):
            raise ValueError
        return order_id
    except (TypeError, ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="套餐信息已变化或结算已过期，请刷新页面后确认") from None


def _checkout_intents(email: str, detail: dict) -> list:
    order_id = "ord_" + pysecrets.token_hex(12)
    expires_at = int(time.time()) + configs.order_pending_ttl
    return [{**cycle, "preview_order_id": order_id, "checkout_intent": _checkout_intent(
        order_id, email, cycle['id'], expires_at,
    )} for cycle in plans.duration_options(detail["tier"], detail["density"], seat_count=detail['seat_count'])]


@app.get("/store", response_class=HTMLResponse)
async def store_page(request: Request, expired: str = "", plan: str = ""):
    email, redirect = _page_auth(request)
    if redirect is not None and request.cookies.get(configs.user_session_cookie):
        return redirect
    public_guest = redirect is not None
    # 入口链接（Dashboard 的「购买 Pro」）用 ``?plan=`` 指定要预选的档位。
    # 只有目录里真实存在的 plan_id 才生效，未知/缺失/畸形一律退回默认档 ——
    # 这样查询串既不能改变「默认落地」这一既有行为，也不能把任意字符串塞进
    # 结算表单的 hidden 值。校验走 :func:`plans.plan_detail`，与结算页同源。
    offers = plans.all_plans()
    selected = next((item for item in offers if item['id'] == plan), None)
    if selected is None:
        from utils.launch_pricing import DEFAULT_PLAN
        selected = next((item for item in offers if item['id'] == DEFAULT_PLAN), None)
        if selected is None:
            selected = next((item for item in offers if item['id'] == _STORE_DEFAULT_PLAN),
                            next((item for item in offers if item['days'] == 30), offers[0] if offers else None))
    # Duration changes price and retention, not current vehicle capacity. Reuse
    # within this render only; the next visit/checkout must see current stock.
    seed = _user_seed(email) if email else ""
    by_vehicle = {}
    availability = {}
    for item in offers:
        key = (item['tier'], item['density'], item['seat_count'])
        if key not in by_vehicle:
            by_vehicle[key] = seed_lifecycle.capacity_check(
                item['tier'], item['density'], seed=seed, seat_count=item['seat_count'])
        availability[item['id']] = by_vehicle[key]
    return _render_with_csrf(
        request, "store.html",
        {
            "public_guest": public_guest,
            "expired": bool(expired),
            "selected": selected,
            "offers": offers,
            "availability": availability,
            "nav_active": "store",
        },
    )


@app.get("/checkout", response_class=HTMLResponse)
async def checkout_page(request: Request, plan: str = "", order: str = ""):
    email, redirect = _page_auth(request)
    if redirect:
        return redirect
    detail = plans.plan_detail(plan)
    order_state = None
    if order:
        found = store.get_order(order, strict=True)
        if not found or found.get('email') != email:
            raise HTTPException(status_code=404, detail="订单不存在")
        detail = plans.order_detail(found)
        if not detail:
            raise HTTPException(status_code=409, detail="原订单套餐信息不可用，请联系客服")
        status = (found.get("status") or "").lower()
        if status == "pending" and int(time.time()) - int(found.get("created_at") or 0) > configs.order_pending_ttl:
            status = "expired"
        order_state = {"order_id": found['order_id'], "amount": found['amount'],
                       "currency": found.get('currency') or 'CNY',
                       "payment_method": found.get('payment_method') or '', "status": status}
    elif not detail or not detail['listed']:
        return RedirectResponse(url="/store", status_code=303)

    # Existing orders do not acquire new intents or current catalog cycles.
    cycles = [] if order_state else _checkout_intents(email, detail)
    selected_intent = next((cycle for cycle in cycles if cycle['id'] == detail['id']),
                           {"checkout_intent": "", "preview_order_id": ""})
    provider = payment.get_provider()
    cap = _plan_capacity(detail, email)
    from gateway.subscriptions import format_entitlement_time
    from utils import feature_quota_service
    try:
        quota_preview = feature_quota_service.purchase_preview(email, detail)
        quota_preview['observed_label'] = format_entitlement_time(quota_preview.get('observed_at')) if quota_preview.get('observed_at') else ''
    except (ValueError, store.StoreError, sqlite3.Error):
        quota_preview = {'available': False}
    error = ""
    return _render_with_csrf(
        request, "checkout.html",
        {
            "plan": detail,
            "duration_options": cycles,
            "checkout_intent": selected_intent["checkout_intent"],
            "preview_order_id": selected_intent["preview_order_id"],
            "order_state": order_state,
            "is_mock": bool(provider and getattr(provider, "is_mock", False)),
            "payable": provider is not None or bool(payment.payment_methods()),
            "payment_methods": payment.payment_methods(),
            "capacity": cap,
            "quota_preview": quota_preview,
            "error": error,
            "nav_active": "store",
        },
        status_code=200,
    )


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(request: Request, fulfil: str = ""):
    email, redirect = _page_auth(request)
    if redirect:
        return redirect
    try:
        subs = _user_subscriptions(email, strict=True)
        recent_orders = _order_rows(email, strict=True)[:4]
        from utils import feature_quota_service
        quota_uid = (store.get_user_auth(email, strict=True) or {}).get('user_id')
        for sub in subs:
            try:
                sub['feature_quota'] = feature_quota_service.entitlement_view(quota_uid, sub['entitlement_id'])
            except (ValueError, sqlite3.Error, store.StoreError):
                sub['feature_quota'] = {'status': 'unknown', 'available': None}
        # Money may be verified before a service window exists. Such orders
        # have no entitlement card yet, but must not fall back to free trial.
        pending_paid_orders = [
            {"order_id": o["order_id"], "plan_label": _order_plan_label(o),
             "amount": _money(o.get("amount")), "currency": o.get("currency") or "CNY"}
            for o in store.list_orders(email=email, strict=True)
            if o.get("status") == "paid" and o.get("activation_status") in (
                "pending_time_verification", "window_reconciliation_required")
        ]
        announcements = communications.list_announcements(email, limit=3)
    except store.StoreError:
        return _render_with_csrf(request, "dashboard.html", {
            "email": email, "nav_active": "dashboard", "load_failed": True,
        }, status_code=503)

    # 各档分别说明付款与开通；未接通的档位不能复用其它档入口。
    # ``fulfil`` 只承载 :func:`_allocation_message` 认识的匿名代码，未知值退化到
    # 通用文案，不会被原样回显。
    fulfilment_pending = any(s["healthy"] and not s["serviceable"] for s in subs)
    fulfilment_msg = ""
    if fulfil == "ok":
        fulfilment_msg = "账号分配已完成，可以开始使用了。"
    elif fulfil:
        fulfilment_msg = _allocation_message(fulfil)
    elif fulfilment_pending:
        # 失败原因没有落库（不为它新增列，免得同一件事有第二份真相），所以首次渲染
        # 页面保留已付款事实，并给出联系客服的路径。
        fulfilment_msg = ("部分套餐服务暂不可用。正常套餐可以继续使用，其余请联系客服。"
                         if any(s.get('service_unavailable') for s in subs) else
                         "部分套餐已付款待开通。已开通的套餐可以继续使用，其余请联系客服。")

    # 试用状态：DB 故障时渲染明确的不可用态，不使用零余额。
    trial_ctx: dict = {}
    try:
        ts = trials.trial_state(email, strict=True)
        eff = entitlements.effective_tier(_user_seed(email))
        # 有付费权益时试用区块收起（不展示），但要让模板知道已付费。
        has_paid = bool(pending_paid_orders or any(s.get("healthy") for s in subs))
        trial_ctx = {
            "trial_db_ok": True,
            "trial_mode": ts.get("mode", "count"),
            "trial_started_at": ts.get("started_at"),
            "trial_expires_at": ts.get("expires_at"),
            "trial_seconds_left": ts.get("remaining_seconds", 0),
            "trial_granted": ts["granted"],
            "trial_tier": ts["tier"],
            "trial_total": ts["total"],
            "trial_entry_url": "/chat/enter/trial" if configs.chat_hosts else "/?token=" + _user_seed(email),
            "trial_used": ts["used"],
            "trial_reserved": ts["reserved"],
            "trial_remaining": ts["remaining"],
            "trial_admission_balance": ts["admission_balance"],
            # 入口不可用时的**真实原因**（匿名代码，见 trials.trial_blocked_reason）。
            # 模板原来只有一个兜底分支，把「买过但到期」和「未验证/被封禁」渲染成
            # 同一句「当前账号状态不支持使用试用额度」—— 到期用户的账号是 active 的，
            # 这句话会把他推去找客服解封一个根本没被封的账号。判据与 reserve 同源，
            # 所以页面说得出的原因，就是准入裁决会给出的那一个。
            "trial_block_reason": trials.trial_blocked_reason(email, strict=True),
            # entry_enabled: 有试用权益且至少有一次未被在途占住的额度
            "trial_entry_enabled": (
                eff == ts["tier"] and eff in ("plus", "pro")
                and not has_paid
                and ts["granted"]
                and ts["remaining"] > 0
            ),
            # all_in_flight: 额度未耗尽但全被在途预留占住（显示「忙碌」而非「耗尽」）
            "trial_busy": (
                eff == ts["tier"] and eff in ("plus", "pro")
                and not has_paid
                and ts["granted"]
                and ts["admission_balance"] > 0
                and ts["remaining"] == 0
            ),
            # exhausted: 注册赠额全部已结算用完
            "trial_exhausted": ts["granted"] and ts["admission_balance"] <= 0,
            "has_paid_plan": has_paid,
            "has_holding_plan": any(sub.get("holding") for sub in subs),
        }
    except store.StoreError:
        logger.error("[saas] dashboard trial_state unavailable")
        trial_ctx = {"trial_db_ok": False}

    try:
        benefit_ctx = benefits_view.context(email, **getattr(request.state, 'benefits_feedback', {}))
    except store.StoreError:
        benefit_ctx = {"benefits_unavailable": True}
    return _render_with_csrf(
        request,
        "dashboard.html",
        {
            "email": email,
            "seed": _user_seed(email),
            "subscriptions": subs,
            "pending_paid_orders": pending_paid_orders,
            "test_entries": test_access.entries(email),
            **benefit_ctx,
            "free_entry_enabled": bool(configs.chat_origins.get('free')),
            "chat_preconnect_origins": list(configs.chat_origins.values()),
            "recent_orders": recent_orders,
            "announcements": announcements,
            "nav_active": "dashboard",
            "fulfilment_msg": fulfilment_msg,
            "fulfilment_pending": fulfilment_pending,
            **trial_ctx,
        },
    )


@app.get("/wallet", response_class=HTMLResponse)
async def wallet_page(request: Request, redeem_msg: str = ""):
    """套餐与订单：保留旧地址兼容。

    读库用 ``strict=True`` 并区分故障态：**「读不到」与「你没有」必须分开**。
    非严格读会把一次锁库变成空列表，页面于是说「还没有套餐」——把我们的故障
    说成用户的处境，用户会去重新下单。
    """
    email, redirect = _page_auth(request)
    if redirect:
        return redirect
    from utils import onboarding_commerce
    try:
        filters = onboarding_commerce.OrderFilters.from_query(request.query_params)
    except ValueError:
        raise HTTPException(400, '订单筛选条件无效，请检查状态与时间范围') from None
    query = {key: request.query_params.get(key, '') for key in ('status', 'order_id', 'since', 'until')}
    export_query = urlencode({key: value for key, value in query.items() if value})
    try:
        subscriptions = _user_subscriptions(email, strict=True)
        source = onboarding_commerce.orders(email=email, filters=filters)
        orders = _order_rows(email, strict=True, source=source)
    except store.StoreError:
        logger.error("[saas] wallet lookup unavailable")
        return _render_with_csrf(
            request,
            "wallet.html",
            {"email": email, "seed": _user_seed(email), "subscriptions": [],
             "orders": [], "redeem_msg": None,
             "nav_active": "wallet", "load_failed": True},
            status_code=503,
        )
    return _render_with_csrf(
        request,
        "wallet.html",
        {
            "email": email,
            "seed": _user_seed(email),
            "subscriptions": subscriptions,
            "orders": orders,
            "order_filters": query,
            "order_filter_active": bool(export_query),
            "order_export_query": export_query,
            "order_statuses": onboarding_commerce.STATUSES,
            "order_filter_date": lambda value: (
                _fmt_date(int(value)) if value and value.isdigit() else value),
            "redeem_msg": redeem_msg or None,
            "nav_active": "wallet",
            "load_failed": False,
        },
    )


@app.get("/usage", response_class=HTMLResponse)
async def usage_page(request: Request):
    """Keep the established page entrypoint on the shared task-detail query."""
    from gateway.usage_details import usage_page as task_usage_page
    return await task_usage_page(request)


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, pw_msg: str = "", msg: str = ""):
    """账户与安全（``INTERFACE_DESIGN.md`` §3.6 的四区块）。

    会话列表与注销相关的数据在 ``gateway.user.settings_context`` 里组装 —— 那里才是
    会话 cookie 与吊销机制的家，页面只负责把它渲染出来。

    到期注销由启动清理与定时任务处理；设置页也通过统一入口幂等清理。
    """
    from gateway import chat_access, account_surface
    if chat_access.current() and account_surface.is_exclusive():
        from gateway.chatgpt import chatgpt_html
        return await chatgpt_html(request)
    email, redirect = _page_auth(request)
    if redirect:
        return redirect
    from gateway.user import purge_deleted_accounts
    purge_deleted_accounts()
    return _render_with_csrf(
        request,
        "settings.html",
        {
            "email": email,
            "pw_msg": pw_msg or None,
            "msg": msg or None,
            "nav_active": "settings",
            **settings_context(request, email),
        },
    )


# ---------------------------------------------------------------------- 动作

@app.post("/api/checkout")
async def api_checkout(request: Request):
    """下单：建 pending 单 → 交给支付 provider。

    权益只认 ``paid``，而置 paid 只能经 :func:`_settle_order`（provider 激活路径），
    页面侧无法直接把订单写成已支付。
    """
    email = _current_email(request)
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    plan_id = (form.get("plan") or "").strip()
    detail = plans.plan_detail(plan_id)
    if not detail or not detail["listed"]:
        raise HTTPException(status_code=400, detail="套餐已下架或无效，请重新选择")
    requested_duration = (form.get("duration") or "").strip()
    if requested_duration and requested_duration != detail["duration"]:
        # The duration is duplicated in the plan id for human-readable forms and
        # reconciliation.  Reject disagreement instead of silently pricing one
        # cycle while the browser claims another.
        raise HTTPException(status_code=400, detail="订单周期参数不一致")
    intent_order_id = _verify_checkout_intent(form.get("checkout_intent") or "", email, detail["id"])
    existing = store.get_order(intent_order_id, strict=True)
    if existing:
        if existing.get("email") != email or existing.get("tier_id") != detail["id"]:
            raise HTTPException(status_code=409, detail="此结算单已用于其他周期，请重新下单")
        return RedirectResponse(url=f"/payment/result?order_id={intent_order_id}", status_code=303)

    # 支付渠道未配置 → 拒绝下单（fail-closed）。没接真支付时宁可不能买，
    # 也不能让用户点一下就白拿套餐。
    try:
        method = (form.get('method') or '').strip()
        if method == 'wechat':
            method = 'wxpay'
        default = payment.require_provider() if not method else None
        provider = payment.provider_for_method(method) if method else default
        if provider.name in ('epay', 'stripe') and not method:
            method = next(m['value'] for m in payment.payment_methods()
                          if (m['value'] == 'stripe') == (provider.name == 'stripe'))
        if provider.name not in ('epay', 'stripe'):
            method = ''
    except payment.PaymentError as e:
        return _render_with_csrf(
            request, "checkout.html",
            {"plan": detail, "is_mock": False, "payable": False,
             "duration_options": plans.duration_options(detail["tier"], detail["density"], seat_count=detail["seat_count"]),
             "order_state": None, "payment_methods": [],
             "preview_order_id": intent_order_id,
             "nav_active": "store", "error": str(e)},
            status_code=503,
        )

    # The unique preview ID is the idempotency key; only its first claimant begins payment.
    order_id = intent_order_id
    try:
        created = store.create_order(order_id, email, detail["id"], str(detail["price"]), status="pending",
                                     payment_provider=provider.name, payment_method=method,
                                     currency=payment.expected_currency(), if_absent=True, reserve_capacity=True)
    except store.OrderCapacityError:
        raise HTTPException(status_code=409, detail="套餐或续费车型不兼容，请重新确认套餐。")
    if not created:
        existing = store.get_order(order_id, strict=True)
        if not existing or existing.get("email") != email or existing.get("tier_id") != detail["id"]:
            raise HTTPException(status_code=409, detail="此结算单已用于其他周期，请重新下单")
        return RedirectResponse(url=f"/payment/result?order_id={order_id}", status_code=303)

    order = store.get_order(order_id, strict=True) or {}
    if (order.get('catalog_version'), order.get('snapshot_seat_count'), order.get('duration_seconds'),
            order.get('amount_minor'), order.get('currency')) != (
            detail['version'], detail['seat_count'], detail['days'] * 86400,
            detail['amount_minor'], detail['currency']):
        # A catalog edit can win after preview verification but before the
        # order transaction. Never initiate payment for that changed promise.
        store.expire_order(order_id)
        raise HTTPException(409, '套餐信息刚刚更新，请刷新后重新确认；本次未发起付款')
    try:
        begin = await run_in_threadpool(provider.begin, order)
    except payment.PaymentError as e:
        return _result_page(request, order, notice=str(e), status_code=503)

    # mock 渠道：立即结算（仅本地联调；真实渠道走异步回调 /api/payment/callback）
    if begin.get("auto_settle"):
        try:
            receipt = payment.mock_receipt(provider, order, now=int(time.time()))
            outcome = _fulfil_order(order_id, receipt=receipt)
        except (store.StoreError, payment.PaymentError):
            # 结算没落库就等于这次付款没变成权益，不能假装成功把人送回控制台。
            logger.error("[saas] mock settlement unavailable")
            return _result_page(
                request, order,
                notice="系统繁忙，本次支付未能完成结算，请稍后重试。",
                status_code=503,
            )
        # 记一条带 source=mock_auto_settle 的审计：演示结算绝不能被误读成真实收款。
        if outcome.get("settled"):
            audit.record("payment.settled", subject=audit.subject_id(email), detail={
                "order_id": order_id, "amount": detail["price"],
                "currency": payment.expected_currency(), "tier_id": detail["id"],
                "source": "mock_auto_settle",
            })
        # 落点必须是支付结果页（§3.1：付款后必须有确定感的落点）。
        # 303 到 Dashboard 让「成没成、能不能接着付」没有任何落点。
        return RedirectResponse(url=f"/payment/result?order_id={order_id}", status_code=303)

    # 渠道给了收银台地址也先落在结果页：待支付态必须有一个看得见、回得来的落点
    # （网络中断或用户按了浏览器后退时，那个地址已经不在历史里了），
    # 「继续支付」按钮才是真正把人送去渠道的那一步。
    # 未给地址（渠道异步回跳）同样如此：状态等回调落库后由用户刷新这一页看到。
    return RedirectResponse(url=f"/payment/result?order_id={order_id}", status_code=303)


def _unfulfillable(order_id: str) -> bool:
    """订单能否被这版代码激活；不能则置 ``failed`` 并返回 True。

    套餐下架后，旧的 pending 单再也解析不出 ``plan_detail``，``_settle_order``
    会永远返回 False。若照常回 500，支付网关会无限重投一笔谁也激活不了的单。
    置终态 + 告警，让重投停下来、让人来处理（补发或退款）。
    """
    order = store.get_order(order_id)
    if not order or (order.get("status") or "") != "pending":
        return False
    if plans.plan_detail(order.get("tier_id") or ""):
        return False
    logger.error(
        f"[saas] order {order_id} paid for a delisted plan "
        f"{order.get('tier_id')!r}; marked failed, needs manual fulfilment"
    )
    store.update_order_status(order_id, "failed")
    return True


def _settle_order(order_id: str) -> bool:
    """激活订单：单事务内叠加同档有效期并置 paid。重复调用不会延长有效期。

    累加语义（同 email 同档从现有到期时间往后叠、跨档各自并行）由
    :func:`utils.store.settle_order` 在一个 ``BEGIN IMMEDIATE`` 事务里完成 ——
    读和写之间不再有窗口，跨连接、跨进程都成立，因此这里不再持任何进程内锁。

    ``StoreError`` 向上传播而不是吞成 False：数据层故障要重投，重复回调不该重投，
    这两件事必须是可分的结果。
    """
    return store.settle_order(order_id)


@app.api_route("/api/payment/epay/notify", methods=["GET", "POST"])
@app.post("/api/payment/stripe/webhook")
@app.post("/api/payment/callback")
async def api_payment_callback(request: Request):
    """支付回调入口。真伪校验（签名）由 provider 的 ``verify`` 负责。

    不做任何登录态判断 —— 回调来自支付网关而非浏览器，鉴权靠 provider 签名。

    mock 渠道直接 403：mock 没有签名可验（``verify`` 永远返回 None），这个口一旦
    对外可达，任何注册用户「建单 + 自投回调」两步就能把自己的单置成已支付。
    mock 的结算全走 ``api_checkout`` 的 ``auto_settle``，本入口对它毫无用处。

    验签**不等于**可信结算：``payment.validate_callback`` 还会拿库里的订单逐条比对
    金额、币种、provider 事务 id 归属与重放（见 ``utils/payment`` 模块文档）。
    只有这一步过了才允许进入 ``_fulfil_order``。
    """
    callback_provider = ('epay' if request.url.path.endswith('/epay/notify') else
                         'stripe' if request.url.path.endswith('/stripe/webhook') else None)
    provider = payment.get_provider(callback_provider, for_callback=True) if callback_provider else payment.get_provider()
    if not provider:
        raise HTTPException(status_code=503, detail="支付渠道未开通")
    if getattr(provider, "is_mock", False):
        raise HTTPException(status_code=403, detail="演示渠道不接受支付回调")
    if provider.name == 'stripe':
        payload = {'raw_body': await request.body(), 'signature': request.headers.get('stripe-signature', '')}
    elif provider.name == 'epay':
        params = request.query_params if request.method == 'GET' else await request.form()
        if len(params.multi_items()) != len(params):
            return PlainTextResponse('fail', status_code=400)
        payload = dict(params)
    else:
        try:
            payload = await request.json()
        except Exception:
            payload = dict(await request.form())

    try:
        callback = payment.accept_callback(provider, payload)
        order = payment.validate_callback(provider, callback, bind_transaction=False)
        receipt = payment.verified_receipt(provider, callback)
    except payment.PaymentError as e:
        if e.reason == 'ignored_event':
            return {'ok': True}
        # reason 是固定匿名代码；不记录回调原文（可能含渠道签名等敏感字段）。
        logger.error(f"[saas] payment callback rejected: {e.reason}")
        audit.record("payment.callback_rejected", ok=False,
                     detail={"reason": e.reason})
        if e.reason == "unknown_order":
            # 该单可能还没落库（跨进程可见性），重投是唯一可能补救的动作。
            raise HTTPException(status_code=500, detail="订单激活失败")
        if provider.name == 'epay':
            return PlainTextResponse('fail', status_code=400)
        # 金额 / 币种 / 流水号 / 渠道任何一条不符都是终局：重投一万次也还是不符。
        raise HTTPException(status_code=400, detail="回调校验失败")
    except store.StoreError:
        logger.error("[saas] payment callback verification unavailable")
        raise HTTPException(status_code=500, detail="订单激活失败")

    order_id = order["order_id"]
    # The receipt transaction owns the unique provider transaction index too.
    subject = audit.subject_id(order.get("email") or "")
    # 结算 + 分配。数据层故障必须让网关看到失败并重投，否则这笔钱就静默沉没了。
    try:
        receipt = payment.reconcile_receipt_time(receipt, callback.time_evidence_id)
        outcome = _fulfil_order(order_id, receipt=receipt)
    except payment.PaymentError as exc:
        audit.record('payment.callback_rejected', ok=False, subject=subject,
                     detail={'order_id': order_id, 'reason': exc.reason, 'source': 'provider_callback'})
        if provider.name == 'epay':
            return PlainTextResponse('fail', status_code=400)
        raise HTTPException(status_code=400, detail='付款事实与已记录信息不一致')
    except store.StoreError:
        logger.error("[saas] payment callback settlement unavailable")
        raise HTTPException(status_code=500, detail="订单激活失败")

    if not outcome["paid"]:
        # 例外是重投也救不回来的单（套餐已下架）—— 置 failed 告警，不让网关空转。
        if _unfulfillable(order_id):
            audit.record("payment.unfulfillable", ok=False, subject=subject,
                         detail={"order_id": order_id, "reason": "plan_delisted"})
            return {"ok": False, "detail": "订单需人工处理"}
        raise HTTPException(status_code=500, detail="订单激活失败")

    # 走到这里付款已经落库，且重复投递不会延长有效期。剩下的只是账号分配：
    # 分配失败同样回 200 —— 钱确实收到了，重投回调也解决不了容量问题。
    # 恢复路径是 Dashboard 上的显式重试入口；重复回调会顺带再试一次。
    if outcome["settled"]:
        audit.record("payment.settled", subject=subject, detail={
            "order_id": order_id, "amount": order.get("amount"),
            "currency": payment.expected_currency(), "tier_id": order.get("tier_id"),
            "source": "provider_callback",
        })
    # 分配失败的审计由 _fulfil_order 记（两条结算路径共用一处），此处不重复记。
    if provider.name == 'epay':
        return PlainTextResponse('success')
    return {"ok": True, "fulfilled": outcome["allocated"]}


@app.post("/api/fulfillment/retry")
async def api_fulfillment_retry(request: Request):
    """重试把已付费订单绑定到同档健康账号。

    付款事实与账号分配是两件事：已经付过钱、但绑定因为容量未配置或没有同档健康账号
    而失败的用户，需要一个明确且可以反复点击的恢复入口，而不是只能等客服。

    只重试当前登录用户的正式权益，不接收其他用户或订单标识。已有故障席位不自动
    换号；只有全部当前权益实际激活才报告成功。旧版无正式权益记录时保留 Seed
    路由。重试不会修改付款时长或再次扣费，鉴权与 CSRF 与其它用户动作一致。
    """
    email = _current_email(request)
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    ok, reason = _retry_fulfillment(email)
    if ok:
        return RedirectResponse(url="/dashboard?fulfil=ok", status_code=303)
    # 只回传已知代码，未知原因退化到通用文案，URL 里绝不出现原始字符串。
    code = reason if reason in _ALLOCATION_MESSAGES else "failed"
    return RedirectResponse(url=f"/dashboard?fulfil={code}", status_code=303)


@app.post("/api/redeem")
async def api_redeem(request: Request):
    _current_email(request)
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    code = (form.get("code") or "").strip()
    msg = "兑换码功能暂未开放" if code else "请输入兑换码"
    return RedirectResponse(url=f"/wallet?redeem_msg={msg}", status_code=303)


@app.post("/api/password")
async def api_password(request: Request):
    email = _current_email(request)
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    old = form.get("old") or ""
    new = form.get("new") or ""
    # 改密同样要限流。它虽然要求已登录，但 old 字段就是一个密码预言机：
    # 拿到一张会话 cookie 的人可以在这里慢慢猜原密码，猜中即可改密 —— 而改密会吊销
    # 所有会话，等于把「临时借到的登录态」升级成「真正的账号所有权」，真主人被锁在门外。
    # 复用登录的账号桶（同一账号的密码尝试，不论从哪个入口来，都该算在一起）。
    pw_key = _signin_email_key(email)
    if ratelimit.over_limit(pw_key, configs.signin_email_rate_limit,
                            configs.signin_email_rate_window):
        return RedirectResponse(
            url="/settings?pw_msg=密码尝试过于频繁，请稍后再试", status_code=303)
    row = store.get_user_auth(email) or {}
    if not verify_password(old, row.get("password_hash") or ""):
        ratelimit.hit(pw_key, configs.signin_email_rate_window)
        return RedirectResponse(url="/settings?pw_msg=当前密码不正确", status_code=303)
    if len(new) < 8:
        return RedirectResponse(url="/settings?pw_msg=新密码至少 8 位", status_code=303)
    store.upsert_user_auth(email, password_hash=hash_password(new))
    # 改密必须吊销此前签发的全部会话 —— 否则「我改了密码」并不能把偷走 cookie 的人赶走，
    # 而这正是用户改密码的主要动机。
    try:
        pw_version = store.bump_pw_version(email)
    except store.StoreError as e:
        # 不能报「已更新」了事：密码变了但旧会话还活着，用户会以为自己安全了。
        logger.error(f"[saas] 改密后吊销会话失败 {email}: {e}")
        return RedirectResponse(
            url="/settings?pw_msg=密码已更新，但旧登录状态未能全部失效，请联系客服",
            status_code=303,
        )
    # 证明了知道旧密码 → 清账号桶，本人不该因为之前几次笔误还被卡着
    ratelimit.reset(pw_key)
    resp = RedirectResponse(url="/settings?pw_msg=密码已更新，其他设备需重新登录", status_code=303)
    # 当前这台设备换发新版本的 cookie：它刚刚证明了自己知道旧密码，没理由把操作者自己踢下线。
    _set_session_cookies(request, resp, email, pw_version)
    return resp


# ------------------------------------------------------------------ 对账兜底

@app.on_event("startup")
async def _start_payment_reconcile():
    """把「pending 订单主动对账」挂到既有的定时任务调度器上。

    只依赖回调的后果是「用户付了钱、回调丢了，订单永远停在 pending 且无人知晓」。
    这里只做注册：真正的扫描逻辑在 ``utils.payment_reconcile``，结算路径复用
    :func:`_fulfil_order`（不新增第二条结算实现）。

    注册失败不影响进程启动 —— 运营台另有 ``POST /admin/orders/reconcile`` 可以手工
    触发，且失败会记 error 日志。
    """
    from utils import payment_reconcile
    payment_reconcile.register_scheduler_job()
