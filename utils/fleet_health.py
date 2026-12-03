"""Periodic account health check (fleet 健康检查).

Probes every account and writes a three-state status into ``accounts.status``:
  healthy   - /backend-api/me returned JSON whose identity matches the account's
              own authenticated JWT user
  unhealthy - circuit-dead, in the error list, unusable credential, or the probe
              did not produce that evidence
  disabled  - manual override; never probed or overwritten here

This module *reads* the antiban verdicts (dead list, error list, cooldown) rather
than re-deriving them. It is a liveness probe, not a second health model.

多维探测（dimensions）
---------------------
一个账号的可用性不是一个比特。2026-09 的 Pro 号池事故就是单维探针的直接后果：
探针只打 ``/backend-api/me``（access token 维度），而 RT/ST 是一条**独立**的失效
路径 —— access token 在自己的 ``exp`` 内一直返回 200，探针于是持续报 healthy，
而真实承载对话的那条链路（``f/conversation`` → ``refresh_cached_frontend`` →
官网会话换票）早已死掉。于是三个 pro 账号静默失效数日。

所以每个账号分三维取证，逐维记录 ``status`` / ``reason`` / 观测时间（见
``DIMENSION_*`` 与 ``get_last_dimensions``）：

  credential    凭据：access token 是否有效（``/backend-api/me`` 身份一致），
                以及 ``sess-`` 凭据能否**当场**换出一枚新的 access token。
                换票失败 = 这条凭据的会话已死，即使它缓存里的 AT 还没过期。
  service       服务路径：``POST /backend-api/conversation/init`` 是否被接受。
                这是真实对话链路用的同一条上游接口。
  capabilities  能力：该账号**按功能**的剩余额度（``limits_progress[]``），
                一次 init 请求顺带返回，零额外成本。

逐维结论与账号状态的关系（刻意不对称，避免把「额度用完」变成「账号不可用」）：

  - credential / service 出现**终态鉴权拒绝**（401／403+JSON／身份不符）→ 账号
    不可用，写 ``unhealthy``，reason 为那一维的原因。这就是防复发的关键：
    service 维失败不再被 AT 维的成功掩盖。
  - 能力维耗尽（某功能 ``remaining <= 0``）→ **不改账号状态**。准入规则是运营的
    决定，不是探测器的：把生图额度用完的账号整条踢出号池会改变选号行为。它如实
    记进维度（``status=failed``、``reason=capability_exhausted``），由面板解释。
  - 端点不存在／429／5xx／超时／反爬挑战 → ``unknown``（有界失败）。这些是**关于
    探针的**事实，不是关于账号的证据：``conversation/init`` 与 ``/wham/usage`` 都是
    抓包 surface，随时可能变动。把探测失败当成账号结论，正是要修的 bug 的反面。


状态模型：``resolve_account_status`` 把每个能限制账号的来源（人工停用、熔断判定、
错误列表、``accounts.status``）折叠成 healthy / degraded / unhealthy / dead /
disabled 之一，扫描与面板共用它。``accounts.status`` 本身仍然只写
healthy/unhealthy —— 其余状态由人工或熔断器持有。

恢复：非 healthy 的账号经 ``diagnose_access_token`` 重新取证（不能用 verify_token，
原因见其 docstring），并且必须在 ``_RECOVERY_DWELL_SECONDS`` 内持续探针成功才会
恢复；任何一次失败都重置计时。

判据约束（探针是证据来源，所以证据标准必须高于"连上了"）：
  1. HTTP 200 不构成成功。登录墙、Cloudflare 页面、空 body、非 JSON 一律失败——
     被挡在墙外的死号如果被判 healthy，路由会继续把流量送给它；
  2. 成功 = JSON 对象 且 body.id 与本账号 access_token 里的 chatgpt_user_id 一致。
     拿到别人的身份或一个通用页面，都不是"这个账号可用"的证据；
  3. 请求带 workspace 作用域头（chatgpt-account-id），否则 Plus/Pro 的工作区权益
     不归属，探到的可用性不是这个账号真实的可用性；
  4. 畸形/过期 token、身份不可验证 → 直接判 unhealthy，不发上游请求；
  5. 代理只用**既有**显式绑定（routing 绑定 → 账号行 proxy_url）。探针不给账号
     分配新出口：那会破坏粘性绑定，并让健康结论对应到另一条链路；
  6. 日志与指标只含匿名标识、状态码与原因枚举；token 前缀、代理串、异常原文
     与上游 body 一律不落；
  7. 目标只取显式配置的 CHATGPT_BASE_URL：显式为空 = 没有目标，不发请求、不构造
     客户端、也不回落到真实站点。探针测的必须是运维配的那条上游。
"""

import asyncio
import hashlib
import json
import math
import random
import time
import sqlite3
from typing import Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException

from weakref import WeakValueDictionary

import utils.globals as globals
import utils.store as store
from chatgpt.authorization import verify_token
# ``_build_nextauth_cookie_header`` 直接复用抓取侧的分片规则：NextAuth 的 JWE 超过
# 4KB 时会被拆成 ``.0/.1/.2`` 多条 cookie，健康探针必须按同一规则组装，否则一个
# 完全有效的多片会话会被探成「无效」—— 一个只由复制粘贴产生的假故障。
from chatgpt.refreshToken import _build_nextauth_cookie_header, rt2ac, sess2ac
from utils import configs
from utils.Client import Client
from utils.Logger import logger
from utils.antiban import circuit as antiban_circuit
from utils.antiban.concurrency import anon_id
from utils.routing import get_bound_proxy
from utils.token_type import detect_token_type
from utils.upstream_challenge import is_bot_challenge

# Upstream exposes Pro Lite as a distinct workspace plan. It still uses the
# managed Pro routing family, but admission must retain the real plan label so
# the inventory and live-subscription check agree. Keep this allowlist closed:
# an absent or unknown plan remains unverifiable.
SUPPORTED_PLAN_TYPES = frozenset(("free", "plus", "prolite", "pro"))
_PLAN_TYPE_ALIASES = {
    "free": "free",
    "plus": "plus",
    "pro": "pro",
    "prolite": "prolite",
    "pro lite": "prolite",
    "pro-lite": "prolite",
    "pro_lite": "prolite",
}


def _normalize_plan_type(value) -> Optional[str]:
    """Return the canonical upstream plan label, or ``None`` if unknown."""
    if not isinstance(value, str):
        return None
    return _PLAN_TYPE_ALIASES.get(value.strip().lower())

# 单个账号的探针结果原因枚举。UI/运维按此区分业务状态，故保留；上游原文一律丢弃。
REASON_OK = "ok"
REASON_CIRCUIT_DEAD = "circuit_dead"
# 账号行自己就是 dead（与熔断器的 dead 列表分开持有）。
REASON_PERSISTED_DEAD = "persisted_dead"
REASON_ERROR_LIST = "error_list"
REASON_AUTH_FAILED = "auth_failed"
REASON_TOKEN_MALFORMED = "token_malformed"
REASON_TOKEN_EXPIRED = "token_expired"
REASON_IDENTITY_UNVERIFIABLE = "identity_unverifiable"
REASON_IDENTITY_MISMATCH = "identity_mismatch"
REASON_NOT_JSON = "not_json"
REASON_UNAUTHORIZED = "unauthorized"
REASON_FORBIDDEN = "forbidden"
REASON_RATE_LIMITED = "rate_limited"
REASON_UPSTREAM_5XX = "upstream_5xx"
REASON_HTTP_ERROR = "http_error"
REASON_NETWORK_ERROR = "network_error"
PROXY_ATTEMPT_TIMEOUT = 18  # Leave room for another exit inside the 45/55s probe budget.
REASON_INTERNAL_ERROR = "internal_error"
# 显式空的 CHATGPT_BASE_URL：没有探针目标。这不是账号的问题，也不许回落到真实站点。
REASON_NO_BASE_URL = "no_base_url"
# 探针已成功，但 dwell 未满：仍不接流量，也不对外报成 healthy。
REASON_RECOVERING = "recovering"
# 人工停用：这不是健康问题，探针不参与判定。
REASON_DISABLED = "disabled"

# ---- 凭据维度：官网会话换票（RT/ST 这条独立失效路径） ----
# 会话已死、换不出新的 access token。这是**终态**：缓存里的 AT 还没过期，不代表
# 这条凭据还能用。
REASON_SESSION_EXCHANGE_FAILED = "session_exchange_failed"
# 上游以 200 + 无 accessToken 回答（未登录）。与 401 同义，只是表达方式不同。
REASON_SESSION_UNAUTHENTICATED = "session_unauthenticated"
# 换出来的 AT 属于**别的**账号：这条 cookie 不是这个账号的会话。
REASON_SESSION_IDENTITY_MISMATCH = "session_identity_mismatch"

# ---- 服务路径维度 ----
# 真实承载对话的那条链路拒绝了这次调用（终态鉴权拒绝）。
REASON_SERVICE_PATH_FAILED = "service_path_failed"

# ---- 有界失败（探针事实，不是账号证据） ----
# 端点不存在／请求形状被拒：``conversation/init`` 是抓包 surface，不是公开契约。
REASON_ENDPOINT_UNSUPPORTED = "endpoint_unsupported"
# 上游反爬挑战：这次没放行，不能据此说账号不可用。
REASON_UPSTREAM_CHALLENGE = "upstream_challenge"
# 这一维根本没走到：前一个维度已经判死，或者账号被人工停用/错误列表挡住。
REASON_NOT_PROBED = "not_probed"

# ---- 能力维度 ----
# 至少一个功能额度的 remaining 已经归零。账号仍可路由（准入规则不由探测器改写），
# 但「按功能」这一维如实记为不可用。
REASON_CAPABILITY_EXHAUSTED = "capability_exhausted"
# 服务路径答了，但响应里没有额度向量：这一维没有观测（≠ 都还有额度）。
REASON_CAPABILITY_UNAVAILABLE = "capability_unavailable"

# 维度状态词表。与账号状态刻意分开：``unknown`` 表示「这次没拿到证据」，它既不是
# 可用也不是不可用，绝不能被折叠成后者。
DIM_CREDENTIAL = "credential"
DIM_SERVICE = "service"
DIM_CAPABILITIES = "capabilities"

DIM_STATUS_OK = "ok"
DIM_STATUS_FAILED = "failed"
DIM_STATUS_UNKNOWN = "unknown"
DIM_STATUS_NOT_APPLICABLE = "not_applicable"

# 服务路径探针：真实对话链路用的同一条上游接口。一次请求同时校验服务路径**并**
# 返回全功能额度向量（``limits_progress[]``）。2026-09-14 对生产 pro 账号实测：
# 连续两次调用返回的 remaining 完全一致（deep_research 244 / image_gen 1000），
# ``conversations`` 行数不变 —— 零额度成本、无写副作用（见收口报告的实测证据）。
_SERVICE_PATH = "/backend-api/conversation/init"
_SERVICE_BODY = {"conversation_mode_kind": "primary_assistant"}
# 官网会话换票端点，与 ``frontend_sync`` / ``refreshToken`` 用的是同一个。
_SESSION_PATH = "/api/auth/session"
# ``/api/auth/session`` 的既有调用方一律用 chrome124 + Chrome UA（frontend_sync 与
# refreshToken 都是），探针沿用同一形状，不引入第三种指纹。
_SESSION_IMPERSONATE = "chrome124"
_SESSION_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
# backend-api 探针沿用既有指纹，不改。
_API_IMPERSONATE = "safari15_3"

# 整轮扫描的节奏间隔：大号池不要一次打满上游。
_PACING_SECONDS = 0.2

# 恢复所需的持续成功时长。单次成功不足以恢复：一个抖动或半坏的账号会在一次
# 侥幸响应后被重新放回流量。任何一次失败都会重置该计时。
_RECOVERY_DWELL_SECONDS = 900

# 匿名指标：reason → 次数。不含任何账号标识。
_health_events: Dict[str, int] = {}

# token -> 当前成功连击的起点（首次成功且已认证的探针时间）
_recovery_state: Dict[str, int] = {}
# token -> {"status", "reason", "checked_at"}：最近一次判定，供面板解释失败原因
_last_verdict: Dict[str, Dict[str, object]] = {}
# token -> {"checked_at", "dimensions": {维度 -> {"status", "reason", ...}}}
# 逐维结论。**不**参与折叠：账号状态由 check_account_detail 的 fold 决定，这里只
# 回答问题「是哪一维坏了」，面板与运维按此定位。
_last_dimensions: Dict[str, Dict[str, object]] = {}


# ---------------------------------------------------------------------------
# 统一账号状态模型
#
# ``accounts.status`` 不是唯一能让账号不可用的来源：熔断器另有 dead 判定，错误列表
# 是独立的内存信号，人工停用则是运营决定。扫描与面板必须给出同一个折叠后的答案，
# 并且这个答案在任何时候都不能把一个受限账号说成可用。
# ---------------------------------------------------------------------------

STATUS_HEALTHY = "healthy"
STATUS_DEGRADED = "degraded"
STATUS_UNHEALTHY = "unhealthy"
STATUS_DEAD = "dead"
STATUS_DISABLED = "disabled"

STATUS_LABELS = {
    STATUS_HEALTHY: "正常",
    STATUS_DEGRADED: "降级",
    STATUS_UNHEALTHY: "异常",
    STATUS_DEAD: "已熔断",
    STATUS_DISABLED: "停用",
}
# 未建模的取值不是「正常」：没有证据表明可用时，面板不能替它下结论。
STATUS_UNKNOWN_LABEL = "未知"

# 处于这两个状态时探针要重新取证；也因此它们是唯一需要走 dwell 的入口状态。
_RECOVERABLE_STATUSES = (STATUS_UNHEALTHY, STATUS_DEGRADED, STATUS_DEAD)

# The scheduler wakes every ten minutes, while a successful health result stays
# fresh for fifteen minutes.  This gives each account one bounded probe per
# interval without forcing a full-fleet probe on every scheduler tick.
PERIODIC_HEALTH_CHECK_TTL_SECONDS = 15 * 60

# 需要运维关注的状态。人工停用不在其中：那是运营决定，不是健康问题。
IMPAIRED_STATUSES = (STATUS_DEGRADED, STATUS_UNHEALTHY, STATUS_DEAD)


def is_impaired(status: Optional[str]) -> bool:
    return status in IMPAIRED_STATUSES


def resolve_account_status(token: str, persisted_status: Optional[str] = None) -> str:
    """把每个能限制账号的来源折叠成一个状态。

    优先级：人工停用 > dead（熔断器或账号行）> 持久化 degraded > 错误列表 > 已被证实的
    healthy。其余情况——未建模的取值、缺失的账号行——一律落到 ``unhealthy``：面板不得从
    「没有记录」推断出「可路由」。
    """
    if persisted_status is None:
        persisted_status = (store.get_account(token) or {}).get("status")
    if persisted_status == STATUS_DISABLED:
        return STATUS_DISABLED
    if persisted_status == STATUS_DEAD or antiban_circuit.is_token_dead(token):
        return STATUS_DEAD
    from utils import configs
    if configs.enable_antiban:
        from utils.antiban import protection
        if protection.snapshot(token).get('manual_reason'):
            return STATUS_UNHEALTHY
    if persisted_status == STATUS_DEGRADED:
        return STATUS_DEGRADED
    if token in globals.error_token_list:
        return STATUS_UNHEALTHY
    if persisted_status == STATUS_HEALTHY:
        return STATUS_HEALTHY
    return STATUS_UNHEALTHY


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, STATUS_UNKNOWN_LABEL)


def health_rate(statuses: Sequence[str]) -> int:
    """探针可管理账号中处于 healthy 的百分比。

    人工停用的账号不计入分母：运营把账号关掉是一个决定，不是健康结果，把它算成
    unhealthy 会让这个比率描述别的东西。全停用的池子报 0，而不是虚高的 100%。
    """
    counted = [s for s in statuses if s != STATUS_DISABLED]
    if not counted:
        return 0
    return round(100 * counted.count(STATUS_HEALTHY) / len(counted))


def _count(reason: str) -> None:
    _health_events[reason] = _health_events.get(reason, 0) + 1


def get_health_stats() -> Dict[str, int]:
    """按 reason 的匿名计数。"""
    return dict(_health_events)


def reset_health_stats() -> None:
    _health_events.clear()


def reset_recovery_state() -> None:
    """清空进程内的恢复证据（测试与显式复位用）。"""
    _recovery_state.clear()
    _last_verdict.clear()
    _last_dimensions.clear()


def get_last_verdict(token: str) -> Dict[str, object]:
    """最近一次判定的 ``{"status", "reason", "checked_at"}``；未知账号返回 {}。"""
    return dict(_last_verdict.get(token) or {})


def get_last_dimensions(token: str) -> Dict[str, object]:
    """最近一次逐维结论 ``{"checked_at", "dimensions": {...}}``；未探过返回 {}。

    ``dimensions`` 的键是 ``DIM_CREDENTIAL`` / ``DIM_SERVICE`` / ``DIM_CAPABILITIES``，
    值是 ``{"status": DIM_STATUS_*, "reason": <reason 枚举>, ...}``。能力维额外带
    ``features`` / ``blocked`` / ``exhausted``。
    """
    return dict(_last_dimensions.get(token) or {})


def capability_remaining(token: str, feature: str) -> Optional[float]:
    """该账号某个功能的剩余额度；没有观测到就返回 None（而不是 0）。

    ``None`` 与 ``0`` 语义相反：前者是「不知道」，后者是「确实用完了」。把前者
    当成后者会让一次探测失败变成一次错误的限流。
    """
    dimensions = get_last_dimensions(token).get("dimensions") or {}
    capabilities = dimensions.get(DIM_CAPABILITIES) or {}
    features = capabilities.get("features") or {}
    entry = features.get(feature) or {}
    remaining = entry.get("remaining")
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
        return None
    return remaining


def _record_verdict(token: str, status: str, reason: str, checked_at: int,
                    dimensions: Optional[Dict[str, object]] = None) -> Tuple[str, str]:
    """记录并返回一次判定。原因枚举同时进入匿名指标与面板的失败原因。

    逐维结论与判定**同批**写入：分两次写会让「这一轮的 status」和「上一轮的
    dimensions」短暂共存，面板于是在那一瞬间显示一个从未发生过的组合。
    """
    _count(reason)
    verdict: Dict[str, object] = {"status": status, "reason": reason, "checked_at": checked_at}
    if dimensions is not None:
        verdict["dimensions"] = dimensions
        # 逐维记录替换而不合并：一份记录只描述一次观测。合并会让上一轮的 ok 与这一轮
        # 的 failed 同时留在里面，面板就没法回答「现在到底哪一维坏了」。
        _last_dimensions[token] = {"checked_at": checked_at, "dimensions": dimensions}
    _last_verdict[token] = verdict
    return status, reason


def _decode_jwt_payload(token: str) -> dict:
    """解码 JWT payload（不校验签名，只取身份/有效期字段）。任何失败返回 {}。

    本地实现而不是复用 gateway 的同名函数：健康探针不应把自己挂到网关线上。
    """
    if not token or "." not in token:
        return {}
    try:
        import base64
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _identity_of(access_token: str) -> Tuple[Optional[str], dict]:
    """返回 (原因枚举 or None, {"user_id", "account_id"})。

    None 表示凭据本身可用于探测；否则调用方必须在**不发请求**的情况下判 unhealthy。
    """
    if not access_token or not isinstance(access_token, str):
        return REASON_TOKEN_MALFORMED, {}
    claims = _decode_jwt_payload(access_token)
    if not claims:
        return REASON_TOKEN_MALFORMED, {}

    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        return REASON_TOKEN_MALFORMED, {}
    if exp <= time.time():
        return REASON_TOKEN_EXPIRED, {}

    auth = claims.get("https://api.openai.com/auth") or {}
    if not isinstance(auth, dict):
        return REASON_IDENTITY_UNVERIFIABLE, {}
    user_id = auth.get("chatgpt_user_id") or auth.get("user_id") or ""
    if not user_id:
        # 没有账号用户标识 → 无法判断响应属于谁 → 探针拿不到可用的证据。
        return REASON_IDENTITY_UNVERIFIABLE, {}
    return None, {"user_id": user_id, "account_id": auth.get("chatgpt_account_id") or ""}


def _resolve_proxy(token: str):
    """既有的显式出口绑定；没有绑定就**不带**代理。

    旧实现在无绑定时 random.choice(configs.proxy_url_list)，等于探针替账号做了一次
    新的出口分配：粘性绑定被打破，而且健康结论对应的是另一条链路。
    """
    bound = get_bound_proxy(token)
    if not bound:
        account = store.get_account(token) or {}
        bound = account.get("proxy_url")
        if not bound:
            saved = account.get("fingerprint") or {}
            if isinstance(saved, str):
                saved = json.loads(saved)
            if isinstance(saved, dict):
                bound = saved.get("proxy_url")
    # The normal chat path also falls back to the configured pool when an
    # account has no sticky egress. Probe through that same pool; probing direct
    # would classify a proxy-only deployment as unhealthy for the wrong reason.
    if not bound and configs.proxy_url_list:
        bound = random.choice(configs.proxy_url_list)
    if not bound:
        return None
    session_id = hashlib.md5(token.encode()).hexdigest()
    return bound.replace("{}", session_id)


def _materialize_proxy(token: str, proxy_url: Optional[str]) -> Optional[str]:
    """Expand a legacy session-template proxy for one account probe."""
    if not proxy_url:
        return None
    session_id = hashlib.md5(token.encode()).hexdigest()
    return str(proxy_url).replace("{}", session_id)


def _proxy_candidates(token: str) -> List[Optional[str]]:
    """Return the current egress followed by healthy pool candidates.

    The current binding always gets the first attempt.  The remaining exits
    come from the same routing/config pool used by the node health scheduler;
    healthy and never-measured nodes are preferred, while degraded/unusable
    nodes remain a last-resort diagnostic candidate only when no healthy exit
    exists.  Session-template URLs are excluded by ``node_pool`` because they
    create a new provider session on every attempt rather than measure a node.
    """
    current = None
    binding_unavailable = False
    try:
        current = _resolve_proxy(token)
    except HTTPException:
        # Strict binding may reject a dead bucket.  Continue with the known
        # node pool instead of turning that routing error into a credential
        # verdict; if there are no candidates the caller reports proxy_unavailable.
        binding_unavailable = True

    if binding_unavailable and not configs.proxy_url_list:
        try:
            from utils.node_probe import node_pool
            if not node_pool():
                return []
        except Exception:
            return []

    candidates: List[Optional[str]] = []
    if current is not None:
        candidates.append(current)
    elif not binding_unavailable:
        # Direct egress is a valid deployment mode.  Try it before configured
        # proxies when no sticky binding exists.
        candidates.append(None)

    raw_pool: List[str] = []
    try:
        from utils.node_probe import node_pool
        raw_pool.extend(node_pool())
    except Exception as exc:  # pragma: no cover - optional health subsystem
        logger.info(f"[health] {anon_id(token)} proxy pool unavailable={type(exc).__name__}")
    raw_pool.extend(str(url).strip() for url in (configs.proxy_url_list or []) if str(url).strip())

    # Preserve configured order for equal health; active node measurements sort
    # healthy exits ahead of a known degraded one, then the probe itself is the
    # final authority.  Never expose the raw URL in logs.
    seen = {value for value in candidates if value is not None}
    ranked = []
    try:
        from utils import proxy_probe
    except Exception:  # pragma: no cover
        proxy_probe = None
    for index, raw in enumerate(dict.fromkeys(raw_pool)):
        if "{}" in raw:
            continue
        materialized = _materialize_proxy(token, raw)
        if not materialized or materialized in seen:
            continue
        state = proxy_probe.node_state(raw) if proxy_probe is not None else "healthy"
        rank = 0 if state == "healthy" else 1
        ranked.append((rank, index, materialized))
    ranked.sort(key=lambda item: (item[0], item[1]))
    candidates.extend(item[2] for item in ranked)
    return candidates


def _proxy_retry_reason(dimensions: Optional[dict], reason: str) -> Optional[str]:
    """Return the egress-level reason that justifies trying another node."""
    retryable = {REASON_NETWORK_ERROR, REASON_UPSTREAM_CHALLENGE,
                 REASON_RATE_LIMITED, REASON_UPSTREAM_5XX}
    if reason in retryable:
        return reason
    for dimension in (dimensions or {}).get("dimensions", {}).values():
        if isinstance(dimension, dict) and dimension.get("reason") in retryable:
            return dimension["reason"]
    return None


def _dimensions_need_proxy_retry(dimensions: Optional[dict], reason: str) -> bool:
    """Only retry failures attributable to an egress/upstream gate."""
    return _proxy_retry_reason(dimensions, reason) is not None


async def _persist_successful_proxy(token: str, proxy_url: Optional[str]) -> None:
    """Persist a verified alternate egress without changing credential state."""
    if not proxy_url:
        return
    try:
        from utils.antiban import bucket
        if bucket.rebind_account_to_proxy(token, proxy_url):
            return
    except Exception as exc:  # pragma: no cover - routing repair is best effort
        logger.info(f"[health] {anon_id(token)} proxy rebind unavailable={type(exc).__name__}")
    try:
        account = store.get_account(token)
        if account is not None and account.get("proxy_url") != proxy_url:
            store.upsert_account(token, proxy_url=proxy_url)
    except Exception as exc:  # pragma: no cover - probe result remains authoritative
        logger.info(f"[health] {anon_id(token)} proxy binding persist={type(exc).__name__}")


def _content_type(response) -> str:
    headers = getattr(response, "headers", None) or {}
    try:
        items = headers.items()
    except Exception:
        return ""
    for k, v in items:
        if str(k).lower() == "content-type":
            return str(v).lower()
    return ""


def _classify_status(status_code: int) -> str:
    if status_code == 401:
        return REASON_UNAUTHORIZED
    if status_code == 403:
        return REASON_FORBIDDEN
    if status_code == 429:
        return REASON_RATE_LIMITED
    if 500 <= status_code < 600:
        return REASON_UPSTREAM_5XX
    return REASON_HTTP_ERROR


def _verify_identity(response, expected_user_id: str) -> str:
    """把一个 200 响应判成 REASON_OK / REASON_NOT_JSON / REASON_IDENTITY_MISMATCH。

    body 只用于判定，不留存、不进日志。
    """
    if "json" not in _content_type(response):
        return REASON_NOT_JSON
    try:
        body = response.json()
    except Exception:
        return REASON_NOT_JSON
    if not isinstance(body, dict):
        return REASON_NOT_JSON
    actual = body.get("id") or ""
    if actual and actual == expected_user_id:
        return REASON_OK
    return REASON_IDENTITY_MISMATCH


async def _probe_account(token: str, access_token: str, identity: dict,
                         transport: "_ProbeTransport") -> str:
    """/backend-api/me 探针。返回原因枚举（REASON_OK 才算这个账号可用）。

    判据**不放松**（见模块 docstring）：200 不等于成功，成功要求 JSON 且身份一致。
    这一维回答的是「这枚 AT 现在被 backend-api 认不认」，不回答「这条凭据还能不能
    换出新的 AT」—— 后者是凭据维的第二半，见 ``_probe_session_exchange``。

    连接由 transport 统一归还/丢弃（一次检查里可能还有别的维度要用同一条出口）。
    """
    # 显式空 base URL = 没有配置上游，也就没有探针目标。旧实现回落到
    # https://chatgpt.com：那会把运维明确关掉的外呼重新打开，而且探到的可用性
    # 对应的是另一个上游。没有目标就**不构造客户端**，直接返回一个有界原因。
    if not configs.chatgpt_base_url_list:
        logger.info(f"[health] {anon_id(token)} probe skipped reason={REASON_NO_BASE_URL}")
        return REASON_NO_BASE_URL
    base_url = random.choice(configs.chatgpt_base_url_list)
    headers = _api_headers(access_token, identity)

    try:
        r = await transport.get(_API_IMPERSONATE, f"{base_url}/backend-api/me",
                                headers=headers, timeout=15)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        # 只记异常类型：异常原文会带代理地址与上游响应片段
        logger.info(f"[health] {anon_id(token)} probe error={type(e).__name__}")
        return REASON_NETWORK_ERROR
    if r.status_code == 200:
        reason = _verify_identity(r, identity["user_id"])
    elif is_bot_challenge(r.status_code, _content_type(r), getattr(r, "text", ""),
                          getattr(r, "headers", None)):
        # A 403 HTML challenge is an exit/upstream gate, not proof that this
        # credential is invalid.  The caller may safely retry another proxy.
        reason = REASON_UPSTREAM_CHALLENGE
    else:
        reason = _classify_status(r.status_code)
        logger.info(f"[health] {anon_id(token)} probe status={r.status_code} reason={reason}")
    if reason != REASON_OK:
        logger.info(f"[health] {anon_id(token)} probe rejected reason={reason}")
    return reason


def _api_headers(access_token: str, identity: dict) -> dict:
    """backend-api 请求头。工作区作用域头是硬要求：Plus/Pro 的权益按 account 归属，
    缺 ``chatgpt-account-id`` 探到的不是该账号的可用性（模块 docstring 第 3 条）。
    """
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    if identity.get("account_id"):
        headers["chatgpt-account-id"] = identity["account_id"]
    return headers


class _ProbeTransport:
    """一个账号一次检查共用的上游连接，按 impersonate 惰性建客户端。

    ``/api/auth/session`` 沿用 Chrome 形状（frontend_sync / refreshToken 都是），
    backend-api 沿用既有的 safari 形状；两类请求各用自己的连接，不把指纹混用。

    归还方式是**一次**决定：任一次请求出现连接级异常，这一批连接全部 discard ——
    坏掉的出口会把后续请求一起拖坏，而复用一条已知失败的连接只会产出第二个假故障。
    客户端只在真的要用时才建：凭据无效的账号因此一次外呼都不发（模块 docstring 第 4 条）。
    """

    def __init__(self, proxy_url):
        self._proxy_url = proxy_url
        self._clients: Dict[str, object] = {}
        self._dirty = False
        self._released = False

    def _client(self, impersonate: str):
        client = self._clients.get(impersonate)
        if client is None:
            client = Client(proxy=self._proxy_url, impersonate=impersonate)
            self._clients[impersonate] = client
        return client

    async def _send(self, method: str, impersonate: str, url: str, **kwargs):
        try:
            return await getattr(self._client(impersonate), method)(url, **kwargs)
        except asyncio.CancelledError:
            self._dirty = True
            raise
        except BaseException:
            self._dirty = True
            raise

    async def get(self, impersonate: str, url: str, **kwargs):
        return await self._send("get", impersonate, url, **kwargs)

    async def post(self, impersonate: str, url: str, **kwargs):
        return await self._send("post", impersonate, url, **kwargs)

    async def patch(self, impersonate: str, url: str, **kwargs):
        # Client exposes generic request; lightweight test transports may expose patch.
        client = self._client(impersonate)
        try:
            if hasattr(client, "patch"):
                return await client.patch(url, **kwargs)
            return await client.request("PATCH", url, **kwargs)
        except BaseException:
            self._dirty = True
            raise

    async def release(self) -> None:
        """归还这一批连接。幂等；取消路径上也会被调用，所以不能抛。"""
        if self._released:
            return
        self._released = True
        for client in self._clients.values():
            try:
                if self._dirty:
                    await client.discard()
                else:
                    await client.close()
            except Exception as e:  # pragma: no cover - 防御：归还失败不该改变判定
                logger.info(f"[health] transport release error={type(e).__name__}")


def _dim(status: str, reason: str, **extra) -> Dict[str, object]:
    dimension = {"status": status, "reason": reason}
    dimension.update(extra)
    return dimension


def _dimensions_for(**dimensions) -> Dict[str, object]:
    """把三个维度补全成完整的一份记录：缺席的维度如实记 unknown/not_probed。

    缺席必须是 ``unknown`` 而不是 ``ok``：没探过和探过没问题不是一回事，把前者
    写成后者正是把一个未知说成可用。
    """
    complete = {
        DIM_CREDENTIAL: _dim(DIM_STATUS_UNKNOWN, REASON_NOT_PROBED),
        DIM_SERVICE: _dim(DIM_STATUS_UNKNOWN, REASON_NOT_PROBED),
        DIM_CAPABILITIES: _dim(DIM_STATUS_UNKNOWN, REASON_NOT_PROBED),
    }
    complete.update(dimensions)
    return complete


def is_session_credential(token: str) -> bool:
    """这条存储凭据是不是「官网会话」（``sess-``）。

    判据直接复用 ``utils.token_type.detect_token_type``，不另立一套：两处对同一个
    字符串给出不同分类，就会出现「某一维以为自己探过了」这种假覆盖。
    """
    return detect_token_type(token) == "SessionToken"


def _classify_optional_probe(response) -> Tuple[str, str]:
    """把一次**补充**探针的响应判成 ``(维度状态, 原因枚举)``。

    与 ``_probe_account`` 的判据刻意不同。理由不是标准松了，而是证据的作用域不同：
    ``/backend-api/me`` 是本模块既有的主证据，它的失败标准由模块 docstring 的硬约束
    定义，这里一条都不放松。而新增的两维打的是**抓包 surface**（``/api/auth/session``
    与 ``conversation/init`` 都不是公开契约），还可能只是被反爬挡了一下。把这些算成
    「账号不可用」，就是把探针的事实当成账号的结论 —— 与本次事故同一类错误的两面
    （那次是探针的事实没覆盖到真实失效路径，这次会是探针的事实冒充了账号的事实）。

    所以只有**终态鉴权拒绝**才判 ``failed``：401，或 403+JSON（NextAuth 与上游 API
    用 JSON 表达拒绝，用 HTML 表达挑战）。429 / 5xx / 超时 / 挑战 / 端点不存在一律
    ``unknown``，由调用方如实记录，不影响账号整体状态。
    """
    status = int(getattr(response, "status_code", 0) or 0)
    content_type = _content_type(response)
    body = getattr(response, "text", "") or ""
    if is_bot_challenge(status, content_type, body, getattr(response, "headers", None)):
        return DIM_STATUS_UNKNOWN, REASON_UPSTREAM_CHALLENGE
    if status == 401:
        return DIM_STATUS_FAILED, REASON_UNAUTHORIZED
    if status == 403:
        if "json" in content_type:
            return DIM_STATUS_FAILED, REASON_FORBIDDEN
        return DIM_STATUS_UNKNOWN, REASON_UPSTREAM_CHALLENGE
    if status == 429:
        return DIM_STATUS_UNKNOWN, REASON_RATE_LIMITED
    if 500 <= status < 600:
        return DIM_STATUS_UNKNOWN, REASON_UPSTREAM_5XX
    # 404/405/410/501 = 端点不在这里；400 = 端点还在但请求形状不再被接受。
    # 两者都是「抓包 surface 变了」，是关于探针的事实，不是关于账号的证据。
    if status in (400, 404, 405, 410, 501):
        return DIM_STATUS_UNKNOWN, REASON_ENDPOINT_UNSUPPORTED
    return DIM_STATUS_UNKNOWN, REASON_HTTP_ERROR


def _json_object(response) -> Optional[dict]:
    """响应体是 JSON 对象就返回它，否则 None（body 只用于判定，不留存）。"""
    if "json" not in _content_type(response):
        return None
    try:
        body = response.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


async def _probe_session_exchange(token: str, identity: dict,
                                  transport: "_ProbeTransport") -> Tuple[Dict[str, object], str]:
    """官网会话 → 新的 access token。返回 ``(凭据维的会话部分, 新 AT 或 "")``。

    这是 RT/ST **独立失效路径**的唯一证据来源，也是本次事故的直接修复点：access
    token 在自己的 ``exp`` 内一直返回 200，而这条凭据的官网会话可能早已被上游吊销。
    只打 ``/backend-api/me`` 的探针看不见这个差别。

    只读：不写 globals、不落库、不做 cookie 轮换。轮换是 ``sess2ac`` 的业务行为
    （会 rename 账号行、改 token_list），探针只取证；在健康检查里顺手轮换，等于让
    一次探测改变号池的凭据行。
    """
    if not configs.chatgpt_base_url_list:
        return _dim(DIM_STATUS_UNKNOWN, REASON_NO_BASE_URL), ""
    try:
        cookie_header = _build_nextauth_cookie_header(token[len("sess-"):])
    except Exception:
        # 存储形态本身不合法：这不是「会话失效」，是这条凭据根本没法送出去。
        return _dim(DIM_STATUS_FAILED, REASON_TOKEN_MALFORMED), ""
    base_url = random.choice(configs.chatgpt_base_url_list)
    try:
        r = await transport.get(
            _SESSION_IMPERSONATE, f"{base_url}{_SESSION_PATH}",
            headers={"Accept": "application/json", "User-Agent": _SESSION_UA,
                     "Cookie": cookie_header},
            timeout=15)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.info(f"[health] {anon_id(token)} session probe error={type(e).__name__}")
        return _dim(DIM_STATUS_UNKNOWN, REASON_NETWORK_ERROR), ""

    if not 200 <= int(getattr(r, "status_code", 0) or 0) < 300:
        status, reason = _classify_optional_probe(r)
        logger.info(f"[health] {anon_id(token)} session probe status={r.status_code} reason={reason}")
        return _dim(status, reason), ""

    body = _json_object(r)
    if body is None:
        # 2xx 但不是 JSON：不是 NextAuth 的应答（镜像/挑战页）。没有证据，没有反证。
        return _dim(DIM_STATUS_UNKNOWN, REASON_NOT_JSON), ""
    access_token = body.get("accessToken") or body.get("access_token") or ""
    if not isinstance(access_token, str) or not access_token:
        # 上游以 200 + 无 accessToken 回答：未登录。与 401 同义，只是表达方式不同。
        return _dim(DIM_STATUS_FAILED, REASON_SESSION_UNAUTHENTICATED), ""

    reason, claims = _identity_of(access_token)
    if reason == REASON_TOKEN_EXPIRED:
        # 一次**刚刚**换出来的 AT 已经过期：这条会话没有续期能力了。
        return _dim(DIM_STATUS_FAILED, REASON_SESSION_EXCHANGE_FAILED), ""
    if reason is not None:
        # 读不出来的 AT（畸形/缺身份声明）不构成身份判断：不知道 ≠ 失效。
        return _dim(DIM_STATUS_UNKNOWN, reason), ""
    if (claims.get("user_id") != identity.get("user_id")
            or claims.get("account_id") != identity.get("account_id")):
        # 换出来的 AT 属于别的账号：这条 cookie 不是这个账号的会话。
        return _dim(DIM_STATUS_FAILED, REASON_SESSION_IDENTITY_MISMATCH), ""
    return _dim(DIM_STATUS_OK, REASON_OK), access_token


async def _qualify_import_once(lease, expected: dict, transport: "_ProbeTransport", base: str) -> dict:
    """Run one complete admission pass through one already-selected egress."""
    from chatgpt.refreshToken import _extract_rotated_cookie
    cookie = lease.bundle['session_token'].removeprefix('sess-')
    response = await transport.get(_SESSION_IMPERSONATE, base + _SESSION_PATH,
        headers={'Accept': 'application/json', 'User-Agent': _SESSION_UA,
                 'Cookie': _build_nextauth_cookie_header(cookie)}, timeout=15)
    if response.status_code != 200:
        _, reason = _classify_optional_probe(response)
        return {'state': 'retry_wait', 'reason': reason}
    body = _json_object(response) or {}
    user, account = body.get('user'), body.get('account')
    if not isinstance(user, dict) or not isinstance(account, dict) or not user.get('id') or not account.get('id'):
        return {'state': 'rejected', 'reason': 'session_identity_missing'}
    access = body.get('accessToken') or body.get('access_token')
    reason, identity = _identity_of(access if isinstance(access, str) else '')
    live = {'user_id': user['id'], 'account_id': account['id']}
    if reason or any(identity.get(key) != live[key] or expected.get(key) and expected[key] != live[key]
                    for key in live):
        return {'state': 'rejected', 'reason': 'session_identity_mismatch'}
    tier = _normalize_plan_type(account.get('planType') or account.get('plan_type'))
    if tier not in SUPPORTED_PLAN_TYPES:
        return {'state': 'rejected', 'reason': 'subscription_unverified'}
    reason = await _probe_account(lease.token, access, identity, transport)
    if reason != REASON_OK:
        return {'state': 'rejected' if reason == REASON_IDENTITY_MISMATCH else 'retry_wait', 'reason': reason}
    # Session metadata may retain an old paid plan while the live workspace
    # is Free. Require the same workspace's current subscription before
    # publishing inventory; JWT claims alone are not subscription proof.
    subscription = await transport.get(
        _API_IMPERSONATE, f"{base}/backend-api/accounts/check/v4-2023-04-27",
        headers=_api_headers(access, identity), timeout=15)
    if subscription.status_code != 200:
        _, subscription_reason = _classify_optional_probe(subscription)
        return {'state': 'retry_wait', 'reason': subscription_reason}
    subscription_body = _json_object(subscription) or {}
    accounts = subscription_body.get('accounts')
    entry = accounts.get(live['account_id']) if isinstance(accounts, dict) else None
    live_account = entry.get('account') if isinstance(entry, dict) else None
    if not isinstance(live_account, dict):
        return {'state': 'retry_wait', 'reason': 'subscription_unverified'}
    if live_account.get('account_id') != live['account_id']:
        return {'state': 'rejected', 'reason': 'session_identity_mismatch'}
    if live_account.get('is_deactivated'):
        return {'state': 'rejected', 'reason': 'subscription_unverified'}
    live_tier = _normalize_plan_type(live_account.get('plan_type'))
    if live_tier is None:
        return {'state': 'retry_wait', 'reason': 'subscription_unverified'}
    if live_tier != tier:
        return {'state': 'rejected', 'reason': 'subscription_mismatch'}
    service, capabilities = await _probe_service_path(lease.token, access, identity, transport)
    if service['status'] != 'ok':
        return {'state': 'retry_wait', 'reason': service['reason']}
    patch = {'access_token': access}
    rotated = _extract_rotated_cookie(response, cookie)
    if rotated:
        patch['session_token'] = 'sess-' + rotated
    website = await _probe_web_frontend(patch.get('session_token') or lease.bundle['session_token'],
                                       access, identity, transport)
    service.update(website=website['status'], website_reason=website['reason'])
    if website['status'] != DIM_STATUS_OK:
        return {'state': 'retry_wait', 'reason': website['reason']}
    return {'state': 'qualified', 'reason': 'ok', 'patch': patch, 'tier': tier,
            'dimensions': {'credential': _dim('ok', 'ok'), 'service': service,
                           'capabilities': capabilities}}


async def qualify_import(lease, expected: dict) -> dict:
    """Probe an imported web session with bounded proxy failover.

    Only transport/upstream-gate failures are retried. Identity mismatches,
    unauthenticated sessions and credential reauthentication failures remain
    terminal admission evidence and are never hidden by switching exits.
    """
    from utils import credential_maintenance as maintenance
    if not lease.bundle.get('session_token'):
        return {'state': 'rejected', 'reason': 'web_session_missing'}
    if not configs.chatgpt_base_url_list:
        return {'state': 'retry_wait', 'reason': 'no_base_url'}
    try:
        maintenance.submitted(lease)
        candidates = _proxy_candidates(lease.token)
        if not candidates:
            return {'state': 'retry_wait', 'reason': 'proxy_unavailable'}
        last = {'state': 'retry_wait', 'reason': 'probe_unavailable'}
        for index, proxy_url in enumerate(candidates):
            transport = _ProbeTransport(proxy_url)
            try:
                result = await asyncio.wait_for(_qualify_import_once(
                    lease, expected, transport, random.choice(configs.chatgpt_base_url_list)),
                    timeout=PROXY_ATTEMPT_TIMEOUT)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.info(f"[health] {anon_id(lease.token)} qualification error={type(exc).__name__}")
                result = {'state': 'retry_wait', 'reason': 'probe_unavailable'}
            finally:
                await transport.release()
            last = result
            logger.info(f"[health] {anon_id(lease.token)} qualification exit_attempt={index + 1} reason={result.get('reason')}")
            retryable = result.get('reason') in {
                REASON_NETWORK_ERROR, REASON_UPSTREAM_CHALLENGE, REASON_RATE_LIMITED,
                REASON_UPSTREAM_5XX, 'probe_unavailable'}
            if result.get('state') == 'qualified':
                await _persist_successful_proxy(lease.token, proxy_url)
                return result
            if index >= len(candidates) - 1 or not retryable:
                return result
        return last
    except asyncio.CancelledError:
        raise
    except Exception:
        return {'state': 'retry_wait', 'reason': 'probe_unavailable'}


# conversation/init 的响应形状键。2026-09-14 对生产 pro 账号实测，该响应带
# atlas_mode_enabled / banner_info / blocked_features / default_model_slug /
# intended_default_model_slug / limits_progress / model_limits / type。这里只要
# 「至少命中一个」而不是「全部命中」：上游加字段不该让探针失效，而换掉端点会同时
# 丢掉所有键。不匹配判 unknown 而不是 failed —— 形状变了不是账号坏了。
_INIT_SHAPE_KEYS = ("limits_progress", "blocked_features", "model_limits", "default_model_slug")


def _looks_like_init(body: dict) -> bool:
    return any(key in body for key in _INIT_SHAPE_KEYS)


def _parse_capabilities(body: dict) -> Dict[str, object]:
    """把 ``limits_progress[]`` / ``blocked_features[]`` 解析成能力维。

    单位陷阱：``limits_progress[].remaining`` 是**剩余**（``wham/usage`` 的
    ``used_percent`` 才是已用，两套接口单位相反）。这里只读 remaining，不做换算，
    也就不可能混用。

    形状不符的条目直接跳过而不是猜：一次猜测出来的剩余额度会让面板为运维显示一个
    不存在的数。``exhausted``（remaining <= 0）按功能列出，账号状态不受它影响 ——
    准入规则是运营的决定，不是探测器的。
    """
    features: Dict[str, Dict[str, object]] = {}
    raw = body.get("limits_progress")
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("feature_name")
            remaining = item.get("remaining")
            if not isinstance(name, str) or not name:
                continue
            if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
                continue
            reset_after = item.get("reset_after")
            features[name] = {
                "remaining": remaining,
                # 实测是 ISO 时间串（也可能缺席）；形状不符就不存，不猜。
                "reset_after": reset_after if isinstance(reset_after, str) else None,
            }
    blocked = []
    raw = body.get("blocked_features")
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name:
                continue
            limit = item.get("limit")
            blocked.append({
                "name": name,
                "limit": None if isinstance(limit, bool) or not isinstance(limit, (int, float)) else limit,
            })

    exhausted = sorted(name for name, entry in features.items() if entry["remaining"] <= 0)
    if exhausted:
        return _dim(DIM_STATUS_FAILED, REASON_CAPABILITY_EXHAUSTED,
                    features=features, blocked=blocked, exhausted=exhausted)
    if not features:
        # 服务路径答了，但没有额度向量：这一维没有观测，不能报成「都还有额度」。
        return _dim(DIM_STATUS_UNKNOWN, REASON_CAPABILITY_UNAVAILABLE,
                    features={}, blocked=blocked, exhausted=[])
    return _dim(DIM_STATUS_OK, REASON_OK, features=features, blocked=blocked, exhausted=[])


async def _probe_service_path(token: str, access_token: str, identity: dict,
                              transport: "_ProbeTransport") -> Tuple[Dict[str, object], Dict[str, object]]:
    """POST /backend-api/conversation/init：服务路径与按功能额度，一次请求两用。

    返回 ``(服务路径维, 能力维)``。这是真实对话链路用的同一条上游接口，因此它被
    接受本身就是「这条链路可用」的证据；顺带返回的 ``limits_progress[]`` 就是能力维。
    2026-09-14 生产实测：连续两次调用 remaining 完全一致、``conversations`` 行数不变，
    即零额度成本、无写副作用。
    """
    if not configs.chatgpt_base_url_list:
        unavailable = _dim(DIM_STATUS_UNKNOWN, REASON_NO_BASE_URL)
        return unavailable, _dim(DIM_STATUS_UNKNOWN, REASON_NO_BASE_URL)
    base_url = random.choice(configs.chatgpt_base_url_list)
    headers = _api_headers(access_token, identity)
    headers["Content-Type"] = "application/json"
    try:
        r = await transport.post(_API_IMPERSONATE, f"{base_url}{_SERVICE_PATH}",
                                 headers=headers, json=dict(_SERVICE_BODY), timeout=15)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.info(f"[health] {anon_id(token)} service probe error={type(e).__name__}")
        unavailable = _dim(DIM_STATUS_UNKNOWN, REASON_NETWORK_ERROR)
        return unavailable, _dim(DIM_STATUS_UNKNOWN, REASON_NETWORK_ERROR)

    if not 200 <= int(getattr(r, "status_code", 0) or 0) < 300:
        status, reason = _classify_optional_probe(r)
        logger.info(f"[health] {anon_id(token)} service probe status={r.status_code} reason={reason}")
        unavailable = _dim(status, reason)
        return unavailable, _dim(DIM_STATUS_UNKNOWN, REASON_CAPABILITY_UNAVAILABLE)

    body = _json_object(r)
    if body is None or not _looks_like_init(body):
        # 2xx 但不是这个端点的形状：surface 变了。没有证据，也没有反证。
        unavailable = _dim(DIM_STATUS_UNKNOWN, REASON_ENDPOINT_UNSUPPORTED)
        return unavailable, _dim(DIM_STATUS_UNKNOWN, REASON_CAPABILITY_UNAVAILABLE)
    return _dim(DIM_STATUS_OK, REASON_OK), _parse_capabilities(body)


async def diagnose_access_token(token: str) -> str:
    """把存储的凭据换成 access token，**仅用于诊断**。

    这里刻意不用 ``verify_token``。那个函数是路由闸门：它会拒绝任何持久化状态已经是
    unhealthy/degraded 的账号。探针若复用它，就永远无法重新检查它本来要重新检查的
    账号——unhealthy 因此变成一句无期徒刑。

    凭据种类分派与 verify_token 保持一致，以免支持面变小；但它**不**继承两件事：
      - 路由闸门（见上）；
      - 前端会话查询：那回答的是网关的问题，不是「这个账号在上游是否可用」。

    它本身不授予任何权限：调用方仍须通过身份探针与 dwell 窗口，账号才会重新可路由。
    """
    if token.startswith("eyJhbGciOi") or token.startswith("fk-"):
        return token
    if token.startswith("sess-"):
        return await sess2ac(token, force_refresh=False)
    if (token.startswith("rt_") and len(token) >= 60) or len(token) == 45:
        return await rt2ac(token, force_refresh=False)
    return token


async def _diagnose(token: str) -> Tuple[str, Optional[str]]:
    """执行诊断换票；失败时返回 ``("", reason)``。"""
    try:
        return await diagnose_access_token(token), None
    except HTTPException as exc:
        return "", REASON_AUTH_FAILED if exc.status_code in (401, 403) else REASON_NETWORK_ERROR
    except Exception as exc:
        # CancelledError 是 BaseException，不会被这里吞掉；只记异常类型，
        # 异常原文会带代理地址与上游响应片段。
        logger.info(f"[health] {anon_id(token)} diagnosis error={type(exc).__name__}")
        return "", REASON_NETWORK_ERROR


async def check_account_detail(token: str, now: Optional[int] = None) -> Tuple[str, str]:
    """Return ``(probe_status, reason)`` for one account (no status side effects).

    ``probe_status`` is always ``healthy`` or ``unhealthy`` -- the vocabulary
    ``store.apply_health_probe`` accepts. It answers "does the probe find this account
    serving", not "what is this account's canonical status": for the latter (dead /
    disabled / degraded) see ``resolve_account_status``, which the panel uses.

    逐维结论（凭据 / 服务路径 / 能力）随判定记入 ``get_last_dimensions``，由
    ``check_all_accounts`` 落库。这里刻意不写 store：本函数的契约是「无状态副作用」，
    也不该把一个纯取证调用变成一次数据库写。
    """
    now_ts = int(time.time()) if now is None else int(now)

    persisted = (store.get_account(token) or {}).get("status")

    # 人工停用优先：它不是健康问题，也不允许被其他信号（包括错误列表）改写或遮蔽。
    if persisted == STATUS_DISABLED:
        return _record_verdict(token, STATUS_UNHEALTHY, REASON_DISABLED, now_ts)
    if persisted != STATUS_HEALTHY:
        from utils.import_qualification import requires_qualification
        if requires_qualification(token):
            return _record_verdict(token, STATUS_UNHEALTHY, 'import_qualification_pending', now_ts)

    # A dead account is not routable, but it is diagnosable.  Recovery uses the
    # same authenticated upstream probe and dwell gate as other restricted
    # states; the ordinary request path remains fail-closed throughout.
    circuit_dead = antiban_circuit.is_token_dead(token)
    recoverable = persisted in _RECOVERABLE_STATUSES or circuit_dead

    # 错误列表是**派生**信号：store.load_all 会从持久化为 unhealthy 的账号行重建它。
    # 所以当账号本身还带持久化受限状态时，这个列表不能成为它自己的理由——重启后那会让
    # 受限永久化（每轮扫描只记 error_list，永远取不到证据）。只有当列表是账号不可用的
    # **唯一**理由（没有可重新评估的持久化状态）时，它才保持权威、探针让位。
    if token in globals.error_token_list and persisted not in _RECOVERABLE_STATUSES:
        return _record_verdict(token, STATUS_UNHEALTHY, REASON_ERROR_LIST, now_ts)

    try:
        access_token = await verify_token(token)
    except HTTPException:
        if recoverable:
            # 路由闸门按设计拒绝受限账号，所以它的拒绝不构成关于凭据的证据。
            # 走显式诊断路径重新取证（不是绕过判定：下面仍要过身份探针与 dwell）。
            access_token, auth_reason = await _diagnose(token)
            if auth_reason is not None:
                _recovery_state.pop(token, None)
                return _record_verdict(token, STATUS_UNHEALTHY, auth_reason, now_ts)
        else:
            # 未受限的账号保持走生产闸门：诊断路径不得成为 fail-open。
            _recovery_state.pop(token, None)
            return _record_verdict(token, STATUS_UNHEALTHY, REASON_AUTH_FAILED, now_ts)

    reason, identity = _identity_of(access_token)
    if reason is not None:
        # 凭据不可用 → 不发请求。发了也只会拿回一个 401，白打一次上游。
        logger.info(f"[health] {anon_id(token)} not probed reason={reason}")
        _recovery_state.pop(token, None)
        return _record_verdict(token, STATUS_UNHEALTHY, reason, now_ts,
                               dimensions=_dimensions_for(
                                   credential=_dim(DIM_STATUS_FAILED, reason)))

    candidates = _proxy_candidates(token)
    if not candidates:
        _recovery_state.pop(token, None)
        return _record_verdict(token, STATUS_UNHEALTHY, REASON_NETWORK_ERROR, now_ts)

    last_result = (STATUS_UNHEALTHY, REASON_NETWORK_ERROR)
    for index, proxy_url in enumerate(candidates):
        transport = _ProbeTransport(proxy_url)
        try:
            try:
                result = await asyncio.wait_for(_probe_dimensions(token, access_token, identity, transport,
                                                 recoverable, now_ts), timeout=PROXY_ATTEMPT_TIMEOUT)
            except asyncio.TimeoutError:
                last_result = _record_verdict(token, STATUS_UNHEALTHY, REASON_NETWORK_ERROR, now_ts)
                continue
            last_result = result
            observed = get_last_dimensions(token)
            retry_reason = _proxy_retry_reason(observed, result[1])
            if retry_reason is not None:
                if index < len(candidates) - 1:
                    # The transport is discarded below before trying the next exit.
                    continue
                # Optional dimensions deliberately do not poison a healthy
                # account during normal operation, but when every exit returns
                # a challenge/network gate the operator must see that evidence.
                if index > 0 and result[1] == REASON_OK:
                    return _record_verdict(token, STATUS_UNHEALTHY, retry_reason, now_ts,
                                           dimensions=observed)
            if index > 0 and result[1] in (REASON_OK, REASON_RECOVERING):
                await _persist_successful_proxy(token, proxy_url)
            return result
        finally:
            await transport.release()
    return last_result


async def _probe_web_frontend(token, access_token, identity, transport):
    """Verify the authenticated Chat HTML, not merely the bearer API.

    No conversations are created. Use this attempt's exact egress and the same
    Chrome transport, cookie format and bootstrap rules as the mirror renderer.
    Standalone bearer clients outside inventory have no website contract.
    """
    from gateway import frontend_sync as frontend
    from utils import credential_maintenance as maintenance
    row = store.get_account_snapshot(token=token)
    if not is_session_credential(token) and row is None:
        return _dim(DIM_STATUS_NOT_APPLICABLE, REASON_OK)
    if row is not None:
        channel = maintenance._channel(maintenance.metadata(row), 'st',
                                       row['credential_version'], maintenance.bundle_for(row))
        if channel.get('state') in maintenance.STOP_STATES:
            return _dim(DIM_STATUS_FAILED, REASON_SESSION_UNAUTHENTICATED)
        if channel.get('next_retry_at', 0) > time.time():
            return _dim(DIM_STATUS_UNKNOWN, REASON_SERVICE_PATH_FAILED)
    try:
        cookies = frontend._credentials(token, identity['account_id'])
    except frontend.FrontendSessionError:
        return _dim(DIM_STATUS_FAILED, REASON_SESSION_UNAUTHENTICATED)
    if not configs.chatgpt_base_url_list:
        return _dim(DIM_STATUS_UNKNOWN, REASON_NO_BASE_URL)
    cookies.update({'oai-locale': 'zh-CN', 'oai-chat-surface-mode': 'chatgpt',
                    'oai-chat-surface-mode-chat-override-expires-at': str(int(time.time()*1000)+14400000)})
    headers = {'User-Agent': frontend._FETCH_UA, 'Accept-Language': 'zh-CN,zh;q=0.9',
               'oai-language': 'zh-CN', 'ChatGPT-Account-Id': identity['account_id'],
               'Cookie': '; '.join(f'{k}={v}' for k, v in cookies.items())}
    base = random.choice(configs.chatgpt_base_url_list)
    for path in ('/', '/gpts/mine'):
        try:
            response = await transport.get(frontend._FETCH_IMPERSONATE, base + path,
                                           headers=headers, timeout=10)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info(f'[health] {anon_id(token)} website error={type(exc).__name__}')
            return _dim(DIM_STATUS_UNKNOWN, REASON_NETWORK_ERROR)
        if response.status_code != 200 or is_bot_challenge(
                response.status_code, _content_type(response), response.text, response.headers):
            status, reason = _classify_optional_probe(response)
            return _dim(status, reason)
        match = frontend._BOOTSTRAP.search(response.text)
        try:
            bootstrap = json.loads(match.group(1)) if match else {}
        except (ValueError, TypeError):
            bootstrap = {}
        if not isinstance(bootstrap, dict):
            bootstrap = {}
        merged = 'auth' in bootstrap and 'homeModePreferences' in bootstrap and 'entryContext' not in bootstrap
        if path == '/' and merged:
            continue
        session = bootstrap.get('session') or {}
        if not isinstance(session, dict) or bootstrap.get('authStatus') != 'logged_in' or session.get('error'):
            return _dim(DIM_STATUS_FAILED, REASON_SESSION_UNAUTHENTICATED)
        reason, actual = _identity_of(session.get('accessToken'))
        account = session.get('account')
        if (reason or actual != identity or not isinstance(account, dict)
                or account.get('id') != identity['account_id']):
            return _dim(DIM_STATUS_FAILED, REASON_SESSION_IDENTITY_MISMATCH)
        if path == '/gpts/mine' and 'entryContext' not in bootstrap:
            return _dim(DIM_STATUS_FAILED, REASON_SERVICE_PATH_FAILED)
        return _dim(DIM_STATUS_OK, REASON_OK)
    return _dim(DIM_STATUS_FAILED, REASON_SERVICE_PATH_FAILED)


async def _probe_dimensions(token: str, access_token: str, identity: dict,
                            transport: "_ProbeTransport", recoverable: bool,
                            now_ts: int) -> Tuple[str, str]:
    """按维度取证，再折叠成账号状态。调用方负责归还 transport。

    折叠规则（与模块 docstring 一一对应）：凭据维或服务路径维出现**终态**失败 →
    unhealthy，reason 取该维的原因；能力维耗尽只记维度、不改状态；unknown 既不判
    healthy 也不判 unhealthy，它只让那一维的结论停在「不知道」。

    最后一个细节：一旦拿到新换出的 AT，服务路径维就用**它**去探。``f/conversation``
    本来就是在 ``refresh_cached_frontend`` 之后用新签发的那一枚发请求，用旧的缓存 AT
    探到的路径不是用户实际走的那条。
    """
    # --- 凭据维 a：现有 access token 是否被 backend-api 认（判据不放松）---
    reason = await _probe_account(token, access_token, identity, transport)
    if reason != REASON_OK:
        _recovery_state.pop(token, None)
        if reason == REASON_UPSTREAM_CHALLENGE:
            return _record_verdict(token, STATUS_UNHEALTHY, reason, now_ts,
                                   dimensions=_dimensions_for(credential=_dim(
                                       DIM_STATUS_UNKNOWN, reason)))
        return _record_verdict(token, STATUS_UNHEALTHY, reason, now_ts,
                               dimensions=_dimensions_for(credential=_dim(
                                   DIM_STATUS_FAILED, reason,
                                   access_token=DIM_STATUS_FAILED)))

    # --- 凭据维 b：官网会话能否当场换出新的 access token（RT/ST 独立失效路径）---
    session_dim = _dim(DIM_STATUS_NOT_APPLICABLE, REASON_OK)
    if is_session_credential(token):
        session_dim, fresh_access_token = await _probe_session_exchange(token, identity, transport)
        if session_dim["status"] == DIM_STATUS_FAILED:
            _recovery_state.pop(token, None)
            return _record_verdict(token, STATUS_UNHEALTHY, session_dim["reason"], now_ts,
                                   dimensions=_dimensions_for(credential=_dim(
                                       DIM_STATUS_FAILED, session_dim["reason"],
                                       access_token=DIM_STATUS_OK,
                                       session_exchange=DIM_STATUS_FAILED)))
        if fresh_access_token:
            fresh_reason, fresh_identity = _identity_of(fresh_access_token)
            if fresh_reason is None:
                access_token, identity = fresh_access_token, fresh_identity

    # --- 服务路径维 + 能力维：一次请求两用 ---
    service_dim, capabilities_dim = await _probe_service_path(
        token, access_token, identity, transport)
    if service_dim['status'] == DIM_STATUS_OK:
        website = await _probe_web_frontend(token, access_token, identity, transport)
        service_dim = {**service_dim, 'website': website['status'], 'website_reason': website['reason']}
        if website['status'] not in (DIM_STATUS_OK, DIM_STATUS_NOT_APPLICABLE):
            service_dim.update(status=website['status'], reason=website['reason'])
    dimensions = _dimensions_for(
        credential=_dim(DIM_STATUS_OK, REASON_OK, access_token=DIM_STATUS_OK,
                        session_exchange=session_dim["status"],
                        session_reason=session_dim["reason"]),
        service=service_dim, capabilities=capabilities_dim)

    if service_dim["status"] == DIM_STATUS_FAILED or service_dim.get('website') == DIM_STATUS_UNKNOWN:
        # 这一条就是本次事故的修复：服务路径死了，账号不再因为 access token 还能
        # 返回 200 就被报成 healthy。
        _recovery_state.pop(token, None)
        return _record_verdict(token, STATUS_UNHEALTHY, service_dim["reason"], now_ts,
                               dimensions=dimensions)

    # 三维都没有反证。本就健康的账号直接确认；受限账号必须先撑过 dwell。
    if not recoverable:
        _recovery_state.pop(token, None)
        return _record_verdict(token, STATUS_HEALTHY, REASON_OK, now_ts, dimensions=dimensions)

    since = _recovery_state.get(token)
    if since is None:
        _recovery_state[token] = now_ts
        return _record_verdict(token, STATUS_UNHEALTHY, REASON_RECOVERING, now_ts,
                               dimensions=dimensions)
    if now_ts - since < _RECOVERY_DWELL_SECONDS:
        return _record_verdict(token, STATUS_UNHEALTHY, REASON_RECOVERING, now_ts,
                               dimensions=dimensions)

    _recovery_state.pop(token, None)
    return _record_verdict(token, STATUS_HEALTHY, REASON_OK, now_ts, dimensions=dimensions)


async def check_account(token: str, now: Optional[int] = None) -> str:
    """Return the health status of one account (no status side effects)."""
    status, _ = await check_account_detail(token, now=now)
    return status


async def check_all_accounts():
    """Probe every account and sync status + last_health_check. Disabled are skipped.

    单个账号的意外异常只记一次 errors 并继续：一个号把整轮扫描打断，会让其余账号
    的状态无限期停留在上一轮的旧值。内部异常也**不**写进 accounts.status——
    那是我们自己的故障，不是关于这个账号的证据。

    恢复期（探针成功但 dwell 未满）按 ``unhealthy`` 落库并额外计入 ``recovering``：
    计数是保守的，面板可以解释为什么一个探针已经成功的号还没接流量。

    逐维结论落库（``store.set_probe_dimensions``）：状态位回答「能不能接流量」，
    维度回答「哪一维坏了」。落库失败只记一次 errors —— 一份描述性记录写不进去，
    不改变任何账号的可用性判断，更不该让整轮扫描停摆。
    """
    now = int(time.time())
    summary = {"healthy": 0, "unhealthy": 0, "recovering": 0, "skipped_disabled": 0,
               "skipped_changed": 0, "errors": 0}
    for token in list(globals.token_list):
        acct = store.get_account(token)
        if (acct or {}).get("status") == STATUS_DISABLED:
            summary["skipped_disabled"] += 1
            continue
        try:
            status = await check_account(token)
            if not store.apply_health_probe(token, (acct or {}).get("status"), status, now):
                summary["skipped_changed"] += 1
                continue
        except asyncio.CancelledError:
            raise
        except Exception as e:
            summary["errors"] += 1
            _count(REASON_INTERNAL_ERROR)
            logger.error(f"[health] {anon_id(token)} sweep error={type(e).__name__}")
            continue
        summary[status] = summary.get(status, 0) + 1
        if status == STATUS_HEALTHY:
            # The guarded write above just published a healthy status, so the in-memory
            # error list must stop contradicting it: routing reads that list, and a
            # stale membership would make the recovery cosmetic. This is a consequence
            # of a verified recovery, never a cause of one -- it runs only after the
            # authenticated probe succeeded, the dwell elapsed, and the conditional
            # UPDATE matched.
            globals.clear_error_token(token)
            antiban_circuit.revive_token(token)
            from utils.antiban import protection
            protection.recover(token)
        if get_last_verdict(token).get("reason") == REASON_RECOVERING:
            summary["recovering"] += 1
        verdict = get_last_verdict(token)
        if verdict.get('checked_at') == now and acct:
            try:
                from utils.pool_health_evidence import record_verdict
                record_verdict(acct, verdict)
            except (store.StoreError, sqlite3.Error, ValueError, TypeError):
                summary['errors'] += 1
        _persist_dimensions(token, now, summary)
        # Gentle pacing so a large fleet does not hammer the upstream at once.
        if _PACING_SECONDS:
            await asyncio.sleep(_PACING_SECONDS)
    logger.info(
        f"[health] fleet probe done: healthy={summary['healthy']} "
        f"unhealthy={summary['unhealthy']} disabled={summary['skipped_disabled']} "
        f"errors={summary['errors']}"
    )
    return summary


def _persist_dimensions(token: str, now: int, summary: dict) -> None:
    """把本轮逐维结论写进 store。没有观测就不写（不覆盖上一份真实观测）。"""
    observed = get_last_dimensions(token)
    if not observed.get("dimensions"):
        return
    try:
        store.set_probe_dimensions(token, json.dumps(observed, sort_keys=True), now)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        summary["errors"] += 1
        _count(REASON_INTERNAL_ERROR)
        logger.error(f"[health] {anon_id(token)} dimension persist error={type(e).__name__}")


async def check_abnormal_accounts():
    """Diagnose restricted/stale accounts with eight workers; settings are not health."""
    from gateway import admin_pool
    from utils.antiban import cooldown
    now = int(time.time())

    def needs_periodic_probe(row):
        token = row["token"]
        if row.get("status") == STATUS_DISABLED:
            return False
        restricted = (
            row.get("status") in _RECOVERABLE_STATUSES
            or token in globals.error_token_list
            or antiban_circuit.is_token_dead(token)
            or antiban_circuit.circuit_state(token) is not antiban_circuit.CircuitState.CLOSED
            or cooldown.get_next_available(token) > now
        )
        if restricted:
            return True
        last = row.get("last_health_check")
        # Synthetic/legacy rows without credentials cannot be re-probed upstream.
        if not last and not row.get("refresh_info"):
            return False
        try:
            stale = not isinstance(last, (int, float)) or now - int(last) >= PERIODIC_HEALTH_CHECK_TTL_SECONDS
        except (TypeError, ValueError, OverflowError):
            stale = True
        if stale:
            return True
        return False

    candidates = [row["token"] for row in store.list_accounts() if needs_periodic_probe(row)]
    admin_pool.purge_expired_trash()
    pending = iter(candidates)
    results = {"total": len(candidates), "passed": 0, "failed": 0, "inconclusive": 0, "recovered": 0}

    async def worker():
        for token in pending:
            result = await admin_pool._test_result(token)
            results[result["result"]] += 1
            results["recovered"] += bool(result.get("recovered"))
    await asyncio.gather(*(worker() for _ in range(min(8, len(candidates)))))
    return results


_memory_policy_locks = WeakValueDictionary()


async def _maintain_memory_policy(token: str) -> dict:
    # Concurrent manual/periodic checks cannot overwrite a newer failed verdict
    # with a delayed success. Only active/waiting checks retain their locks.
    try:
        account = store.get_account_snapshot(token=token)
    except store.StoreError:
        return {"status": "unknown", "reason": "account_unavailable"}
    if account is None:
        return {"status": "unknown", "reason": "account_unavailable"}
    account_id = account["account_id"]
    key = (store._db_path(), account_id)
    lock = _memory_policy_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _memory_policy_locks[key] = lock
    async with lock:
        return await _maintain_memory_policy_locked(account_id)


async def _maintain_memory_policy_locked(account_id: str) -> dict:
    # A normal credential renewer may win the CAS after settings readback. Retry
    # that specific generation race once immediately instead of waiting 10 min.
    # A newer verdict (including failure) is never overwritten by this retry.
    for _ in range(2):
        result = await _maintain_memory_policy_attempt(account_id)
        if result.get("reason") != "credential_changed":
            return result
    return {"status": "unknown", "reason": "proof_not_persisted"}


async def _maintain_memory_policy_attempt(account_id: str) -> dict:
    """Settings-only preparation. Failures never change account or user status."""
    from gateway.memory_policy import prepare_memory_policy
    now = int(time.time())
    unknown = {"status": "unknown", "reason": "verification_pending"}
    transport = None
    token = ""
    credential_version = None

    def close_pending(reason):
        if token and credential_version is not None:
            try:
                store.set_memory_policy(token, {"status": "unknown", "reason": reason}, int(time.time()),
                                        expected_account_id=account_id,
                                        expected_credential_version=credential_version)
            except store.StoreError:
                # set_memory_policy marks failed writes blocked in this process.
                pass

    try:
        account = store.get_account_snapshot(account_id=account_id)
        if account is None:
            return unknown
        token = account["token"]
        credential_version = account["credential_version"]
        # Close new supply before I/O. Existing seats may use only a retained,
        # account-bound proof at its original timestamp, never a fresh TTL.
        if not store.set_memory_policy(
                token, {"status": "refresh_pending", "reason": "verification_pending"}, now,
                expected_account_id=account_id, expected_credential_version=credential_version):
            return unknown
        access_token = await verify_token(token)
        # Verification can rotate an ST. Follow only the same inventory identity;
        # deleting/reimporting an identical token does not inherit in-flight proof.
        account = store.get_account_snapshot(account_id=account_id)
        if account is None:
            return unknown
        token = account["token"]
        credential_version = account["credential_version"]
        reason, identity = _identity_of(access_token)
        if reason is not None or not identity.get("account_id"):
            result = {"status": "unknown", "reason": "identity_unverifiable"}
        elif not configs.chatgpt_base_url_list:
            result = {"status": "unknown", "reason": "no_base_url"}
        else:
            transport = _ProbeTransport(_resolve_proxy(token))
            result = await prepare_memory_policy(
                transport, random.choice(configs.chatgpt_base_url_list),
                _api_headers(access_token, identity), _API_IMPERSONATE)
        if not store.set_memory_policy(
                token, result, int(time.time()), expected_account_id=account_id,
                expected_credential_version=credential_version):
            current = store.get_account_snapshot(account_id=account_id)
            if current and current["credential_version"] != credential_version:
                payload = store.get_probe_dimensions(current["token"]) or {}
                newer = payload.get("dimensions", {}).get("memory_policy", {})
                if newer.get("credential_version") != current["credential_version"]:
                    return {"status": "unknown", "reason": "credential_changed"}
            close_pending("proof_not_persisted")
            return {"status": "unknown", "reason": "proof_not_persisted"}
        return result
    except asyncio.CancelledError:
        close_pending("verification_cancelled")
        raise
    except Exception as exc:
        close_pending("verification_failed")
        logger.warning(f"[memory] {anon_id(token)} preparation error={type(exc).__name__}")
        return unknown
    finally:
        if transport is not None:
            await transport.release()


async def check_memory_policies():
    """Every 10 minutes, maintain healthy accounts without health/generation probes."""
    candidates = [row["token"] for row in store.list_accounts()
                  if resolve_account_status(row["token"], row.get("status")) == STATUS_HEALTHY]
    pending = iter(candidates)
    summary = {"total": len(candidates), "ok": 0, "failed": 0, "unknown": 0}

    async def worker():
        for token in pending:
            result = await _maintain_memory_policy(token)
            summary[result["status"]] += 1
            if _PACING_SECONDS:
                await asyncio.sleep(_PACING_SECONDS)

    await asyncio.gather(*(worker() for _ in range(min(4, len(candidates)))))
    return summary
