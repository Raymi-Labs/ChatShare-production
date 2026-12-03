"""订阅详情：各档独立展示订单窗口、续费来源与已交付席位的保留期。

窗口端点复用 ``entitlements._order_window``，同档相接或重叠的周期合并。
有效期内续费顺延，到期后付款重新起算；保留期内续费可恢复原席位，
但不会把两个断开的服务窗口合并，也不会改变另一个档位的权益。

保留态只认该档 ``seat_store.reservation_source`` 返回的真实席位来源订单，
截止与天数复用号池的周期、保留期规则。未交付、已释放及其他历史窗口不宣称占位。
本页只读，不分配或迁移席位；提供续费与客服入口，普通购买不提供退款动作。
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from fastapi import Request
from fastapi.responses import HTMLResponse

from app import app  # noqa: F401  (routes are attached with @app.get below)
import utils.plans as plans
import utils.store as store
from utils import seat_store, seed_lifecycle
from utils.Logger import logger
from utils.entitlements import _order_window
from utils.store import StoreError
from gateway.user import _render_with_csrf, page_auth

DAY = 86400
# landing.py 老路径写过裸档位（free/plus/pro），没有时长。按月卡口径兜底 ——
# 与 ``entitlements._LEGACY_TIER_DAYS`` 同一数值，权益层认的这里也必须认。
_LEGACY_PERIOD_DAYS = 30
_SUPPORT_URL = "/help"

# 窗口标签（§3.3 的页面规格）：叠加出来的窗口是「当前窗口」，单独一期是「独立窗口」。
# 已经结束的叠加窗口还叫「当前」是假话，所以按状态换一个词。
_LABEL_STACKED_LIVE = "当前窗口"
_LABEL_STACKED_ENDED = "叠加窗口"
_LABEL_SOLO = "独立窗口"

_STATE_ACTIVE = "active"
_STATE_HOLDING = "holding"
_STATE_ENDED = "ended"

_ACTIVE_TEXT = "生效中"
_HOLDING_TEXT = "已到期 · 保留中"
_ENDED_TEXT = "已结束"

# 排序：在用的窗口在前，保留中的次之，历史最后（同组按到期时间倒序）。
_RANK = {_STATE_ACTIVE: 0, _STATE_HOLDING: 1, _STATE_ENDED: 2}


def _fmt_date(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(int(ts)))


def format_entitlement_time(ts: Optional[int]) -> str:
    """Display persisted business instants in Beijing time, independent of host TZ."""
    if type(ts) is not int or ts <= 0:
        return '未记录'
    return datetime.fromtimestamp(ts, timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')


def _renew_url(plan_id: str, tier: str) -> str:
    """续费落点：结算页，带出该档位当前这一期的套餐。

    入口只带出「买什么」；有效期由 ``store.settle_order`` 按付款时间与同档现有
    到期时间计算，页面不参与定价，也不把到期后的等待时间算进新服务周期。
    老格式订单的档位没有在售套餐，落到该档的共享月卡（与 ``saas._legacy_card`` 同口径）。
    """
    if plans.plan_detail(plan_id or ""):
        return f"/checkout?plan={plan_id}"
    fallback = f"{tier}-shared-1m"
    return f"/checkout?plan={fallback}" if plans.plan_detail(fallback) else "/store"


def _period(order: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """一行已支付订单 → 一个服务周期；套餐无法解析时返回 None（与权益层同口径）。

    优先读取持久化的 ``service_start_at``，补时只延长终点，不移动已付款周期的
    起点。没有服务起点的历史订单沿用「到期日减周期」规则；周期及名称优先认订单
    商业快照，避免后来修改目录改变历史购买的时长。
    """
    window = _order_window(order)
    if not window:
        return None
    tier, created, expires = window
    plan_id = (order.get("tier_id") or "").strip()
    detail = plans.order_detail(order)
    duration = order.get('duration_seconds')
    if type(duration) is not int or duration <= 0:
        duration = (detail['days'] if detail else _LEGACY_PERIOD_DAYS) * DAY
    days = duration // DAY
    start = order.get('service_start_at')
    if type(start) is not int or start <= 0:
        start = expires - duration
        if start <= 0 or start > expires:
            # 历史窗口退化时才退回创建时间，不能覆盖已持久化的服务起点。
            start = int(created)
    return {
        "order_id": order.get("order_id") or "",
        "tier": tier,
        "plan_id": plan_id if detail else f"{tier}-shared-1m",
        "label": detail['kicker'] if detail else f"{plans.TIER_LABEL.get(tier, tier.upper())} · 旧版套餐",
        "days": days,
        "start": start,
        "expires": expires,
    }


def _windows(periods: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """周期列表 → 窗口列表：同档相接者叠加，跨档各自成窗。"""
    by_tier: Dict[str, List[Dict[str, Any]]] = {}
    for period in periods:
        by_tier.setdefault(period["tier"], []).append(period)

    windows: List[Dict[str, Any]] = []
    for tier, group in by_tier.items():
        group.sort(key=lambda p: (p["expires"], p["order_id"]))
        current: Optional[Dict[str, Any]] = None
        for period in group:
            if current is not None and period["start"] <= current["end"]:
                current["parts"].append(period)
                current["end"] = max(current["end"], period["expires"])
                current["start"] = min(current["start"], period["start"])
            else:
                current = {"tier": tier, "start": period["start"],
                           "end": period["expires"], "parts": [period]}
                windows.append(current)
    return windows


def _retained_sources(email: str, now: int, tiers: Iterable[str]) -> Dict[str, int]:
    """只读各档真实席位，返回保留中的来源订单与截止时间。"""
    retained = {}
    try:
        with closing(store._connect()) as conn:
            conn.execute('BEGIN')
            paid = seed_lifecycle._paid_orders(conn, email)
            orders = {order['order_id']: order for order in paid}
            for tier in tiers:
                seat = seat_store.for_user_tier(conn, email, tier)
                source = seat_store.reservation_source(conn, seat, email, tier, now) if seat else None
                if source is None:
                    continue
                order = orders[source]
                window = _order_window(order, conn=conn)
                if window is None or window[2] > now:
                    continue
                days = seed_lifecycle._period_days(order, window[1], window[2], paid, conn=conn)
                until = window[2] + seed_lifecycle.retention_days(days) * DAY
                if until > now:
                    retained[source] = until
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise StoreError('Subscription retention unavailable') from exc
    return retained


def _rows(email: str, now: int) -> List[Dict[str, Any]]:
    """页面数据：窗口行（含叠加来源 / 状态 / 保留期 / 续费落点）。

    只有 ``paid`` 订单进窗口：建单不等于付款，pending 与退款族的单没有任何窗口。
    数据层故障抛 :class:`StoreError`。
    """
    orders = [o for o in store.list_orders(email=email, strict=True)
              if (o.get("status") or "") == "paid"]
    periods = [p for p in (_period(o) for o in orders) if p]
    windows = _windows(periods)

    retained = _retained_sources(email, now, {w['tier'] for w in windows})
    rows = [_row(w, now, retained.get(w['parts'][-1]['order_id'], 0))
            for w in windows]
    rows.sort(key=lambda r: (_RANK[r["state"]], -r["_end"]))
    return rows


def _row(window: Dict[str, Any], now: int, hold_until: int) -> Dict[str, Any]:
    parts = window["parts"]
    base, latest = parts[0], parts[-1]
    stacked = len(parts) > 1
    active = window["end"] > now
    holding = (not active) and hold_until > now

    if active:
        state, state_text = _STATE_ACTIVE, _ACTIVE_TEXT
    elif holding:
        state, state_text = _STATE_HOLDING, _HOLDING_TEXT
    else:
        state, state_text = _STATE_ENDED, _ENDED_TEXT

    if stacked:
        label = _LABEL_STACKED_LIVE if active else _LABEL_STACKED_ENDED
    else:
        label = _LABEL_SOLO

    return {
        "plan": latest["label"],
        "plan_id": latest["plan_id"],
        "state": state,
        "state_text": state_text,
        "window_label": label,
        "window_start": format_entitlement_time(window["start"]),
        "window_end": format_entitlement_time(window["end"]),
        "stacked": stacked,
        # 叠加天数 = 窗口总长里「首期之外」的部分；原到期 = 首期的到期日。
        "overlay_days": max(0, (window["end"] - base["expires"]) // DAY) if stacked else 0,
        "base_expiry": format_entitlement_time(base["expires"]),
        "parts": [{"order_id": p["order_id"], "label": p["label"],
                   "range": f"{format_entitlement_time(p['start'])} → {format_entitlement_time(p['expires'])}",
                   "source": "首个周期" if i == 0 else f"续费叠加 +{p['days']} 天"}
                  for i, p in enumerate(parts)],
        "days_left": max(0, (window["end"] - now + DAY - 1) // DAY) if active else 0,
        "hold_until": format_entitlement_time(hold_until) if holding else "",
        "hold_days": (hold_until - window["end"]) // DAY if holding else 0,
        "renew_url": _renew_url(latest["plan_id"], latest["tier"]),
        "_end": window["end"],
    }


def _page(request: Request, email: str):
    """渲染出口：正常态一份上下文，故障态另一份。"""
    try:
        windows = _rows(email, int(time.time()))
    except StoreError:
        # §3.11：查询失败必须说成故障。渲染成空态等于告诉用户「你没买过」，
        # 那会把他推向重复购买 —— 而他的订阅很可能好好的。
        logger.error("[subscriptions] subscription window lookup unavailable")
        return _render_with_csrf(
            request, "subscriptions.html",
            {"email": email, "nav_active": "wallet", "windows": [],
             "error": "订阅信息暂时无法读取，请稍后重试。若持续如此，请联系客服。",
             "support_url": _SUPPORT_URL},
            status_code=503,
        )
    return _render_with_csrf(
        request, "subscriptions.html",
        {"email": email, "nav_active": "wallet", "windows": windows,
         "error": "", "support_url": _SUPPORT_URL},
    )


@app.get("/subscriptions", response_class=HTMLResponse)
async def subscriptions_page(request: Request):
    """订阅明细（§3.3）：每个窗口从哪到哪、是不是叠加来的、下一步能做什么。"""
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    return _page(request, email)
