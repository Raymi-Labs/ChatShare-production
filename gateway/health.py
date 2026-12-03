"""User-facing algorithm status projection (W4-B: ``GET /api/user/health``).

Owned by the W4 work item. Route order matters: this module is imported before
``gateway.backend``, whose greedy catch-all would otherwise swallow the path.

The projection must be safe to hand to a browser: no tokens, no account or node
identifiers, no upstream error text. Anything that cannot be said in bounded
enum language does not belong in the response.

Shape (``INTERFACE_DESIGN.md`` §6.1)::

    {"seats": [{"seat_id", "plan_name", "plan_id", "state", "detail_code",
                "retry_after_s", "hold_until", "expires_at"}, ...]}

``state`` is the card-level rendering state (§3.2 collapses the twelve
algorithm states of §1.2 into six) and ``detail_code`` is the algorithm-level
reason. The mapping between them lives in :data:`STATE_BY_DETAIL`; it is the
only place a status decision is made, so the dashboard card and the error page
can never disagree about what is wrong.

Two properties this module has to keep:

  * **Read-only.** The endpoint polls every 30s from every open dashboard. It
    never settles a circuit, never extends a cooldown, never binds a bucket and
    never calls the allocation path -- a read that moves the pool is a read that
    breaks it at exactly the moment nobody is watching.
  * **Bounded.** Every string in the response is either a fixed enum member, a
    plan label from the catalog, or an irreversible digest. Upstream text, node
    URLs and credentials have no path into this payload.
"""
from __future__ import annotations

import hashlib
import math
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request

from app import app  # noqa: F401  (routes are attached with @app.get below)
import utils.globals as globals
from utils import configs, entitlements, plans, seed_lifecycle, store
from utils.antiban import bucket as antiban_bucket
from utils.antiban import circuit, concurrency
from utils.store import StoreError

# ---------------------------------------------------------------------------
# §6.1 的两个枚举表
# ---------------------------------------------------------------------------

# 算法状态 → 卡片渲染态（§3.2 的「12 个算法状态收敛为 6 种渲染」）。
# 空串是「正常」的 detail_code：§6.1 的枚举列出的 11 个码与 §1.2 的 11 个非正常态
# 一一对应，正常态（#1）在契约里没有自己的码。这里不发明第 12 个码——多一个
# 「normal」码会让「有码 = 有事」这条读法失效，而面板正是靠那条读法扫列表的。
STATE_BY_DETAIL: Dict[str, str] = {
    "": "normal",
    "account_open": "waiting",
    "half_open": "waiting",
    "busy": "waiting",
    "pending": "waiting",
    "node_degraded": "maintenance",
    "migrating": "maintenance",
    "node_unavailable": "maintenance",
    "account_dead": "maintenance",
    "challenge": "needs_help",
    "holding": "holding",
    "released": "ended",
}

# 挑战族：出现即「这个号需要人工」（§1.2 #7）。它们与频控的区别不是程度而是
# 性质——频控会自己好，挑战不会自动消失，所以两者的用户出口不同（等 vs 找客服）。
_CHALLENGE_KINDS = frozenset({
    circuit.REASON_POW, circuit.REASON_TURNSTILE, circuit.REASON_ARKOSE,
})

# 缺列订单的到期兜底：created_at + 套餐天数（与结算侧同一算法）
DAY = 86400


def _resolve_seed(request: Request) -> str:
    """请求者身份 → seed。

    优先使用已认证 Web 账号自己的 seed，忽略切换账号后遗留的聊天 cookie。
    仅在没有 Web 会话 cookie 时沿用 Seed 入口；失效会话不得回退到旧身份。
    """
    from gateway.reverseProxy import resolve_seed_token

    try:
        from gateway.user import _current_email

        email = _current_email(request)
    except HTTPException:
        if request.cookies.get(configs.user_session_cookie):
            return ""
        return resolve_seed_token(request) or ""
    row = store.get_user_auth(email) or {}
    return str(row.get("seed") or "")


def _bound_account(seed: str) -> str:
    """该 seed 此刻绑定的账号（只读）。

    库里的 ``users.current_account`` 是跨重启的真相源，``globals.seed_map`` 是
    运行期绑定。前者读不到（运营者 seed / 读失败）时用后者兜底，而不是断言「没绑」。
    """
    row = store.get_user(seed) or {}
    account = str(row.get("current_account") or "")
    if account:
        return account
    entry = globals.seed_map.get(seed)
    if isinstance(entry, dict):
        return str(entry.get("token") or "")
    return ""


def _order_expiry(order: Dict[str, Any], detail: Dict[str, Any]) -> Optional[int]:
    """订单 → 到期时间戳；缺列时按 ``created_at + 套餐天数`` 兜底（与结算口径一致）。"""
    expires = order.get("expires_at")
    if expires:
        return int(expires)
    created = int(order.get("created_at") or 0)
    if created <= 0:
        return None
    return created + int(detail["days"]) * DAY


def _subscription_windows(email: str, now: float) -> List[Dict[str, Any]]:
    """该用户的订阅窗口（= 席位），顺序与 Dashboard 卡片一致。

    口径与收益判定同源：**订单是权益的唯一真相源**（``entitlements``），有效窗口
    只保留生效档次里到期最晚的那一张，历史窗口原样保留 —— 这正是 Dashboard 卡片
    列表的顺序，用户侧两处因此不会对同一个席位说两种话。

    解析不出套餐的遗留订单（landing.py 老路径写过裸档位）在这里跳过：它们的卡片
    保持服务端渲染，不会被一个猜出来的状态覆盖。
    """
    windows: List[Dict[str, Any]] = []
    for order in store.list_orders(email=email, strict=True):
        if (order.get("status") or "") != "paid":
            continue
        plan_id = str(order.get("tier_id") or "")
        detail = plans.plan_detail(plan_id)
        if not detail:
            continue
        expires = _order_expiry(order, detail)
        if expires is None:
            continue
        windows.append({
            "plan_id": plan_id,
            "plan_name": plans.plan_short_label(plan_id),
            "tier": detail["tier"],
            "expires": int(expires),
            "live": int(expires) > now,
        })
    effective = entitlements.effective_tier_for_email(email, now)
    candidates = [w for w in windows if w["live"] and w["tier"] == effective]
    current = [max(candidates, key=lambda w: w["expires"])] if candidates else []
    return current + [w for w in windows if not w["live"]]


def _remaining(next_available: float, now: float) -> int:
    """最早可重试时间（秒）。是**下界**，不是恢复时刻的承诺。

    向上取整：显示「还剩 0 秒」而账号其实还在冷却里，比多显示一秒更糟。
    时钟用浮点——先截断成整秒再相减，会凭空多出一秒（``ceil`` 把小数部分抬上去）。
    """
    return max(0, int(math.ceil(float(next_available or 0.0) - now)))


def _at_capacity(account: str) -> bool:
    """In-flight requests are observable, but no longer a service-health gate."""
    return False


def _live_detail(account: str, now: float) -> Tuple[str, int]:
    """生效席位此刻的 ``(detail_code, retry_after_s)``。纯读。

    判定顺序是「离用户最近的证据优先」：账号自身被判死 → 挑战 → 熔断态 → 出口健康
    → 并发。同一个请求可能同时满足多条（例如账号 OPEN 且节点也在降级），顺序告诉
    用户先看哪一个；合并成一句「服务不可用」会让两种完全不同的处置丢了区别。

    OPEN 且退避已过读作 ``half_open``（§1.2 #3 的「OPEN 到期」）：这是**投影**，
    不是结算——真正的 OPEN → HALF_OPEN 边属于准入路径，读接口替它转移会在无人
    请求时凭空推进状态机。
    """
    if not account:
        return "pending", 0
    if circuit.is_token_dead(account):
        return "account_dead", 0
    from utils.antiban import protection
    if configs.enable_antiban:
        if protection.snapshot(account).get('manual_reason'):
            return 'challenge', 0
        wait = protection.remaining(account, 'chat')
        if wait:
            return 'account_open', wait
    snap = circuit.snapshot_circuit_state(account)
    state = str(snap.get("state") or "")
    next_available = float(snap.get("next_available") or 0.0)
    if state == circuit.CircuitState.OPEN.value:
        if str(snap.get("last_error_kind") or "") in _CHALLENGE_KINDS:
            return "challenge", _remaining(next_available, now)
        if next_available <= now:
            return "half_open", 0
        return "account_open", _remaining(next_available, now)
    if state == circuit.CircuitState.HALF_OPEN.value:
        return "half_open", 0

    bucket_id = _current_bucket(account)
    if bucket_id:
        node = antiban_bucket.node_health(bucket_id, now=now)
        if node == "unusable":
            return "node_unavailable", 0
        if antiban_bucket.migration_reason(account, now=now) is not None:
            # 迁移路径（§1.2 #5）：账号在这条路径上说明系统正在换出口，用户什么都不用做
            return "migrating", 0
        if node == "degraded":
            return "node_degraded", 0
    if _at_capacity(account):
        return "busy", max(1, int(float(configs.account_concurrency_wait_seconds)))
    return "", 0


def _current_bucket(account: str) -> str:
    """账号当前所在桶（只读）。未绑定返回空串——那是分配问题，不是出口问题。"""
    if not account:
        return ""
    index = globals.antiban_bucket.get("account_index") or {}
    return str(index.get(account) or "")


def _seat_id(seed: str, window: Dict[str, Any]) -> str:
    """席位的不可逆摘要。席位本身没有持久 id，身份 = (seed, 套餐, 到期时刻)。

    摘要而不是明文：``seat_id`` 会出现在响应体里，而它一旦能反推出 seed，
    §6.1 的匿名化约束就形同虚设。
    """
    raw = f"seat|{seed}|{window['plan_id']}|{window['expires']}"
    return "seat:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _hold_until(seed: str, now: int) -> int:
    try:
        return int(seed_lifecycle.holding_until(seed, now=now) or 0)
    except StoreError:
        # 「没有保留期」与「读不到保留期」必须可分：后者是故障，不能显示成已结束
        raise HTTPException(status_code=503, detail="seat_retention_unavailable")


def seats_for_seed(seed: str) -> List[Dict[str, Any]]:
    """把算法状态投影成席位列表（§6.1 的响应体）。只读。"""
    # 浮点时钟：秒级的比较（到期、保留期）用它，倒计时的取整才不会多出一秒
    now = time.time()
    auth = store.get_user_auth_by_seed(seed) or {}
    email = str(auth.get("email") or "")
    if not email:
        # 运营者 seed / 直传 token：不在 SaaS 生命周期里，没有席位可言。
        return []

    try:
        windows = _subscription_windows(email, now)
    except StoreError:
        raise HTTPException(status_code=503, detail="seats_unavailable")

    hold_until = _hold_until(seed, int(now))
    latest_lapsed = max((w["expires"] for w in windows if not w["live"]), default=0)
    account = _bound_account(seed)
    live_detail, live_retry = _live_detail(account, now)

    seats: List[Dict[str, Any]] = []
    for window in windows:
        if window["live"]:
            detail, retry_after = live_detail, live_retry
            hold = 0
        elif hold_until > now and window["expires"] == latest_lapsed:
            # §1.2 #9：保留中。期限是「数据留到哪天」，不是「几点恢复服务」
            detail, retry_after, hold = "holding", 0, hold_until
        else:
            detail, retry_after, hold = "released", 0, 0
        seats.append({
            "seat_id": _seat_id(seed, window),
            "plan_name": window["plan_name"],
            "plan_id": window["plan_id"],
            "state": STATE_BY_DETAIL[detail],
            "detail_code": detail,
            "retry_after_s": retry_after,
            "hold_until": hold,
            "expires_at": window["expires"],
        })
    return seats


@app.get("/api/user/health")
async def user_health(request: Request):
    """已登录用户的席位状态。响应形状与匿名化约束见模块 docstring。"""
    seed = _resolve_seed(request)
    if not seed:
        raise HTTPException(status_code=401, detail="No seed token")
    return {"seats": seats_for_seed(seed)}
