"""熔断与黑名单自愈。

账号维度的三态熔断（CLOSED / OPEN / HALF_OPEN）——`ALGORITHM_ANTIBAN.md` §4.1 / §7.3：
  累计池只有 {429, auth_invalid}：在 `open_window_s` 内达 `open_threshold` 次 → OPEN。
  OPEN 期间所有请求被拒（§8 不变量 3），`next_available` 是唯一时间下界。
  到期 → HALF_OPEN：只放行**一个**探针（§8 不变量 4）；探针 2xx 且持续
  `min_dwell_s` 无错 → CLOSED 且错误计数清零；探针失败 → OPEN 且冷却按当前梯度重新武装。
  challenge（PoW / Turnstile / Arkose）不参与累计——**单次即 OPEN**（2026-09-15 裁定）。
  退避梯度（§5.2）：`CIRCUIT_429_COOLDOWN × 2^level`，`MAX_LEVEL` 封顶。

为什么不用「退避级别」代替三态：整数级别没有「只发一个探针」的语义。冷却一到就放行，
等于把一个还在被限的号重新投入流量；三态把恢复变成一次受控实验——观察到的恢复才是恢复。

错误分级（每一类都映射到一个**枚举**，日志与指标只出现枚举，不出现上游原文）：
  403 + cf_chl_opt   → bucket 降级 CIRCUIT_403_COOLDOWN；桶内账号一并延长冷却
  403 + 挑战族       → PoW / Turnstile / Arkose 各自归类，账号退避 + 立即 OPEN
  429 account 作用域  → 账号退避 max(上游 Retry-After, 当前梯度) 且累计错误
                        （§8 不变量 1：上游给的值是硬下界）
  429 node 作用域     → 只 degrade_bucket(bucket_id, 同一个 retry_after)；
                        账号的 backoff_level 与冷却都不动（§8 不变量 7）
  401 invalid_grant  → 加入 error_token_list，等 refreshToken 恢复（并累计错误）
  account_deactivated→ 永久黑名单 antiban_dead.json
  account unavailable→ 账号退避（临时不可用，不等于封号）
  5xx                → 轻度退避
  200 成功           → 等级归零；HALF_OPEN 下记下探针成功（dwell 满才转 CLOSED）

死号复活不是本模块的自由行为：revive_token 要求**刚发生的认证探针证据**
（store 里新鲜的 healthy 判定），探针成功的持续时长（dwell）由号池探活负责。
定时自愈只恢复桶，不复活死号。

脱敏约束：detail 可能是上游响应正文（含会话内容、账号信息）。它只用于**分类**，
分类结果是枚举；原文不进日志、不进持久化的 dead 记录、不进指标。
"""

import json
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, Deque, Dict, List, Mapping, Optional, Tuple

import utils.globals as globals
from utils import configs
from utils.antiban import state as durable_state, bucket as _bucket
from utils.antiban import concurrency, cooldown
from utils.antiban.concurrency import anon_id
from utils.Logger import logger

_write_lock = threading.Lock()

# 三态熔断的状态记录：token -> _AccountCircuit。进程内（多 Worker 各自一份，
# guard.coordination_status() 会如实报告这一点，不声称 capacity_is_global）。
_account_circuits: Dict[str, "_AccountCircuit"] = {}
# 转移函数之间会互相调用（_note_account_error → _open_account → _arm_open），
# 用可重入锁；临界区里没有 await，持锁时间是一次字典操作与一次 cooldown 写入。
_state_lock = threading.RLock()

# token -> 0..MAX_LEVEL。三态之前这里是等级的唯一真相；现在它是**派生视图**
# （真相在 _AccountCircuit.backoff_level），保留名字是为了让既有夹具与运维读法
# （clear() / get() / 直接读）继续成立。
_account_backoff_level: Dict[str, int] = {}
_bucket_network_errors = {}  # bucket_id -> 连续网络层错误计数（连接超时/拒绝/DNS）

# 同一桶连续网络层错误阈值；达到后降级 300s（代理本身可能挂了）
_NETWORK_ERROR_THRESHOLD = 3
_NETWORK_ERROR_COOLDOWN = 300

# 错误分类枚举。UI/运维按此区分业务状态，因此必须保留；上游原文一律丢弃。
REASON_CF_CHALLENGE = "cf_challenge"
REASON_POW = "pow_challenge"
REASON_TURNSTILE = "turnstile_challenge"
REASON_ARKOSE = "arkose_challenge"
REASON_RATE_LIMIT = "rate_limit"
REASON_AUTH_INVALID = "auth_invalid"
REASON_ACCOUNT_DEAD = "account_deactivated"
REASON_ACCOUNT_UNAVAILABLE = "account_unavailable"
REASON_UPSTREAM_5XX = "upstream_5xx"
REASON_UNCLASSIFIED = "unclassified"
REASON_NETWORK = "network_error"

# 桶降级事件的指标前缀：`_count` 的键空间已经有 reason[:status]，这里再加一个
# 有界的事件族，好让「熔断真的动作了」可以在指标里查到（只有日志等于查不到）。
EVENT_BUCKET_DEGRADED = "bucket_degraded"

# 熔断事件族（§6 可观测性）：开、半开、探针结果、恢复关闭各自可查。
# 键的取值全部是有界枚举（reason 来自 classify_response_error，探针结果是两个字面量），
# 不随上游输入增长。
EVENT_CIRCUIT_OPEN = "circuit_open"
EVENT_CIRCUIT_HALFOPEN = "circuit_halfopen.entered"
EVENT_CIRCUIT_CLOSED = "circuit_closed.recovered"
EVENT_PROBE_SUCCESS = "circuit_probe.success"
EVENT_PROBE_FAIL = "circuit_probe.fail"

# 429 的归因结果（§5）。没有这个计数就回答不了「我们多久把一次限流算到节点头上」——
# 节点作用域只在有 bucket_id 时才留下 bucket_degraded，账号作用域则完全不留痕。
EVENT_429_SCOPE = "429_scope"

# §6 的「上游 Retry-After 值 vs 梯度值」。规范写的是 histogram；本层的指标原语只有
# 有界计数器，所以先落成计数（winner ∈ {upstream, gradient}）。它已经答得了那个可
# 判定的问题——「上游给的值是否比梯度更严」；分位数的缺口记在这里，不假装已经有了。
EVENT_RETRY_AFTER_WINNER = "retry_after_winner"

# 挑战族：上游明确告知「你得先过这一关」。它们的降载动作一致（账号退避），
# 但**必须分开计数**：PoW 失败、Turnstile 要求、Arkose 要求对应不同的运维动作，
# 合并成一个 unclassified 就只剩「上游拒绝了」这一条信息。
_CHALLENGE_REASONS = frozenset({REASON_TURNSTILE, REASON_ARKOSE, REASON_CF_CHALLENGE})

# 上游确证、但不足以判死的拒绝 → 账号退避（不降级整桶：这些是账号/会话级信号）。
# 两类信号的处置不同，因此不合并成一个并集：
#   挑战族（_CHALLENGE_REASONS）      独立时长 + 单次即 OPEN（§4.1 裁定）
#   account_unavailable（临时不可用） 只退避，不动熔断态（§4.4 的 403 分支只写挑战族）
# 它们共用的是「证据够硬、且只作用于这个号」，不是同一个动作。

# 熔断累计池（§4.1）：只有**速率类**信号参与阈值累计。challenge 是性质不同的
# 信号（账号已进入人工处置流程），单次即 OPEN，不进这个池子。
_ACCUMULATING_REASONS = frozenset({REASON_RATE_LIMIT, REASON_AUTH_INVALID})

# 允许写入持久化 dead 记录与日志的死号原因。未知一律归一到 unclassified，
# 防止调用方把上游响应片段当作 reason 传进来并落盘。
DEAD_REASONS = frozenset({
    REASON_ACCOUNT_DEAD,
    "banned",
    "deactivated",
    "degraded_quality",
    REASON_AUTH_INVALID,
    "manual",
    REASON_UNCLASSIFIED,
})

# 网络层错误的类别枚举。调用方传的是 `type(e).__name__`——那是**任意文本**：
#   * 直接进指标键 = 高基数炸弹（每请求一个新类名就能撑爆指标后端）；
#   * 直接进日志 = 异常类名可被拼接成带账号/上游片段的内容。
# 因此只认已知类别，其余一律入 other，基数被这个集合的大小硬性封顶。
KIND_TIMEOUT = "timeout"
KIND_CONNECT = "connect"
KIND_RESET = "reset"
KIND_DNS = "dns"
KIND_SSL = "ssl"
KIND_PROXY = "proxy"
KIND_PROTOCOL = "protocol"
KIND_OTHER = "other"

NETWORK_KINDS = frozenset({
    KIND_TIMEOUT, KIND_CONNECT, KIND_RESET, KIND_DNS,
    KIND_SSL, KIND_PROXY, KIND_PROTOCOL, KIND_OTHER,
})

_NETWORK_KIND_MAP = {
    "timeouterror": KIND_TIMEOUT,
    "connecttimeout": KIND_TIMEOUT,
    "connecttimeouterror": KIND_TIMEOUT,
    "readtimeout": KIND_TIMEOUT,
    "readtimeouterror": KIND_TIMEOUT,
    "asyncio.timeouterror": KIND_TIMEOUT,
    "connectionerror": KIND_CONNECT,
    "connectionrefusederror": KIND_CONNECT,
    "connectionabortederror": KIND_CONNECT,
    "connectionreseterror": KIND_RESET,
    "brokenpipeerror": KIND_RESET,
    "remotedisconnected": KIND_RESET,
    "gaierror": KIND_DNS,
    "socket.gaierror": KIND_DNS,
    "nodedisconnected": KIND_DNS,
    "sslerror": KIND_SSL,
    "sslcertverificationerror": KIND_SSL,
    "certificateverifyerror": KIND_SSL,
    "proxyerror": KIND_PROXY,
    "sockserror": KIND_PROXY,
    "protocolerror": KIND_PROTOCOL,
    "curl_error": KIND_PROTOCOL,
    "chunkedencodingerror": KIND_PROTOCOL,
    "incompleteread": KIND_PROTOCOL,
}

# 错误的处理策略表。指标之外还要能回答「这一类错误我们会怎么处理」——
# 否则运维只能回去读源码。signal 是识别依据，action 是触发的降载动作。
_ERROR_CLASSES: List[Dict[str, str]] = [
    {"reason": REASON_CF_CHALLENGE, "signal": "403 + cf_chl_opt", "action": "degrade_bucket"},
    {"reason": REASON_POW, "signal": "403 + proof of work", "action": "extend_cooldown"},
    {"reason": REASON_TURNSTILE, "signal": "403 + turnstile required", "action": "extend_cooldown"},
    {"reason": REASON_ARKOSE, "signal": "403 + arkose required", "action": "extend_cooldown"},
    {"reason": REASON_RATE_LIMIT, "signal": "429 / rate-limit", "action": "extend_cooldown"},
    {"reason": REASON_AUTH_INVALID, "signal": "401 + invalid_grant", "action": "error_token_list"},
    {"reason": REASON_ACCOUNT_DEAD, "signal": "account_deactivated / banned", "action": "mark_dead"},
    {"reason": REASON_ACCOUNT_UNAVAILABLE, "signal": "account unavailable", "action": "extend_cooldown"},
    {"reason": REASON_UPSTREAM_5XX, "signal": "5xx", "action": "extend_cooldown"},
    {"reason": REASON_NETWORK, "signal": "transport failure", "action": "degrade_bucket"},
    {"reason": REASON_UNCLASSIFIED, "signal": "anything else", "action": "count_only"},
]

# 分类依据：上游**确证**的标记 → (枚举, 是否要求 403)。顺序即优先级：越具体的越先判。
# 三档可信度：
#   机器令牌（cf_chl_opt / ark0se / proofofwork / account_deactivated ...）：
#     响应正文里出现即成立，与状态码无关——自然语言里不会出现这些串。
#     这类标记**不能**要求 403：挑战页也可能是 503，只认 403 就会把它降级成
#     upstream_5xx（轻度退避），恰好漏掉最该做的整桶降级。
#   自然语言（turnstile / arkose / proof of work）：只有 403 才算挑战，其它状态码
#     的正文里可能出现同一个词（429 的正文提到 turnstile 仍然是频控）。
#   账号状态（account_deactivated / account unavailable）：与状态码无关。
# 约束：detail 只用于匹配，匹配结果才是枚举——原文一律不进日志/指标/落盘。
_CLASSIFY_MARKERS: List[tuple] = [
    ("cf_chl_opt", REASON_CF_CHALLENGE, False),
    ("cf-chl", REASON_CF_CHALLENGE, False),
    ("ark0se", REASON_ARKOSE, False),
    ("proofofwork", REASON_POW, False),
    ("turnstile", REASON_TURNSTILE, True),
    ("arkose", REASON_ARKOSE, True),
    ("proof of work", REASON_POW, True),
    ("account_deactivated", REASON_ACCOUNT_DEAD, False),
    ("account unavailable", REASON_ACCOUNT_UNAVAILABLE, False),
    ("account_unavailable", REASON_ACCOUNT_UNAVAILABLE, False),
    ("account is unavailable", REASON_ACCOUNT_UNAVAILABLE, False),
    ("account not available", REASON_ACCOUNT_UNAVAILABLE, False),
]


def known_error_classes() -> List[Dict[str, str]]:
    """已识别的错误类别 → 处理动作。供快照/运维面板查询（匿名，不含账号标识）。"""
    return [dict(entry) for entry in _ERROR_CLASSES]


def normalize_network_kind(error_kind) -> str:
    """把任意 error_kind 归一到 NETWORK_KINDS 中的一个。

    只通过已知类别映射，未注册的值一律 other——**绝不**把入参截断后当标签用。
    """
    key = str(error_kind or "").strip().lower()
    if not key:
        return KIND_OTHER
    kind = _NETWORK_KIND_MAP.get(key)
    if kind:
        return kind
    # 允许 "TimeoutError" / "timeout" / "asyncio.TimeoutError" 这类同义写法
    for suffix in NETWORK_KINDS:
        if key == suffix or key.endswith("." + suffix) or key.endswith(suffix + "error"):
            return suffix
    return KIND_OTHER


# transport markers in an exception's *text* -> enum. curl_cffi puts the curl
# error code in the message rather than the class name
# (RequestsError("Failed to perform, curl: (35) SSL_ERROR_SYSCALL...")), so
# class-name-only detection would file the most common proxy failure as other.
# The vocabulary matches the gateway's retry predicate: "retried" and "counted
# as network" must not drift apart.
_NETWORK_TEXT_MARKERS = (
    ("ssl_error_syscall", KIND_SSL),
    ("ssl_connect", KIND_SSL),
    ("sslerror", KIND_SSL),
    ("ssl routines", KIND_SSL),
    ("connection reset", KIND_RESET),
    ("connection aborted", KIND_CONNECT),
    ("connection refused", KIND_CONNECT),
    ("connection closed", KIND_RESET),
    ("remote end closed", KIND_RESET),
    ("broken pipe", KIND_RESET),
    ("timed out", KIND_TIMEOUT),
    ("timeout", KIND_TIMEOUT),
    ("recv failure", KIND_PROTOCOL),
    ("send failure", KIND_PROTOCOL),
    ("network is unreachable", KIND_CONNECT),
    ("proxyerror", KIND_PROXY),
    ("proxy error", KIND_PROXY),
    ("socks5", KIND_PROXY),
    ("eof occurred", KIND_PROTOCOL),
)

# Upper bound on walking an exception chain/group: a cycle or a pathologically
# deep chain must still terminate.
_CHAIN_LIMIT = 12


def iter_exception_chain(exc, limit: int = _CHAIN_LIMIT):
    """Bounded walk of exception groups and __cause__/__context__ (outer first).

    Yields exception objects only. No caller may treat an exception's str() as
    loggable content: the text can carry upstream body fragments or a proxy
    credential.
    """
    pending = [exc]
    seen = set()
    while pending and len(seen) < limit:
        current = pending.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        pending.append(current.__cause__)
        pending.append(current.__context__)


def network_kind_from_exception(exc) -> Optional[str]:
    """Normalise an exception (group) to one of NETWORK_KINDS; None if it is not
    a transport failure.

    Order: class name (via normalize_network_kind), then fixed text markers.
    Class names go through the existing map, so standard exceptions such as
    ReadTimeout / ConnectionResetError / gaierror need no extra registration.
    None means "no network-layer evidence"; callers must not invent an enum.
    """
    if exc is None:
        return None
    for current in iter_exception_chain(exc):
        kind = normalize_network_kind(type(current).__name__)
        if kind != KIND_OTHER:
            return kind
        text = str(current).lower()
        if not text:
            continue
        for marker, marker_kind in _NETWORK_TEXT_MARKERS:
            if marker in text:
                return marker_kind
    return None


# 匿名指标：(reason, status) → 次数。不含任何账号标识。
_error_events: Dict[str, int] = {}


def _count(reason: str, status_code: Optional[int] = None) -> None:
    key = f"{reason}:{status_code}" if status_code is not None else reason
    _error_events[key] = _error_events.get(key, 0) + 1


def get_circuit_stats() -> Dict[str, int]:
    """按 reason:status 的匿名计数。"""
    return dict(_error_events)


def reset_circuit_stats() -> None:
    _error_events.clear()


def _normalize_dead_reason(reason: str) -> str:
    """把任意入参归一到枚举，杜绝上游文本落盘/落日志。"""
    r = (reason or "").strip().lower()
    return r if r in DEAD_REASONS else REASON_UNCLASSIFIED


def _persist_dead() -> None:
    with _write_lock:
        with open(globals.ANTIBAN_DEAD_FILE, "w", encoding="utf-8") as f:
            json.dump(globals.antiban_dead_tokens, f, indent=2, ensure_ascii=False)


def bucket_ineligible_reason(bucket_id: Optional[str]) -> Optional[str]:
    """桶此刻是否接收新流量。不合格时返回原因枚举，合格返回 None。

    语义（bucket.py 定义状态，这里只做资格判定）：
      healthy   → 放行；
      degraded  → 降级窗口内拒绝。窗口时间读不到/畸形 → **fail closed**：
                  读不到恢复时间不等于已经恢复；
      dead      → 拒绝。代理已从 routing 移除，桶内账号的出口不再存在；
      未识别状态 → 拒绝。bucket.py 新增状态时必须显式登记，不能静默放行；
      **完全没有这条桶记录** → 放行，但计入 bucket_unknown 异常计数。

    最后一条是刻意的取舍，不是遗漏：bucket.py 在代理从 routing 移除时是**保留**
    bucket 记录并改标 dead 的，所以「有桶 id 却查不到记录」只可能来自状态文件损坏
    或部分写入。在那种情况下全局拒绝会把一次簿记故障放大成整个号池 503；因此这里
    放行并把它变成可查询的异常计数，而不是静默放行。这个取舍属于部署策略，
    是否要改成硬拒绝需要 configs/app 层开关（已作为接口建议提交主控）。

    antiban 关闭时一律放行：关闭开关必须保持既有行为，不能因为残留状态开始拦截。
    """
    if not configs.enable_antiban or not bucket_id:
        return None

    meta = _bucket.get_bucket_meta(bucket_id) or {}
    status = meta.get("status")

    # 主动探测的结果必须作用在**请求路径**上，而不只是「以后的新分配」。
    # ALGORITHM_PROXY §4 给探测定的用途是「在用户受伤**之前**发现坏节点」；只看本地
    # status 的话，本地状态要等真实请求失败并累计到阈值才会变坏 —— 那正好是探测要
    # 避免的那段伤害。合并口径（node_health）= 本地登记处与探测登记处取更严重的那个，
    # 未探测过的节点两边都读作 healthy（fail-open，见 bucket._node_probe_view），
    # 所以这里不会因为「还没测」而误拦。
    #
    # 只在**有桶记录**时查合并口径：记录整条缺失是簿记故障（见下方 status is None
    # 分支的取舍），不能借合并口径把它升级成整个号池 503。
    if meta:
        probed = _bucket.node_health(bucket_id)
        if probed == "unusable":
            return "bucket_dead"
        if probed == "degraded":
            return "bucket_degraded"

    if status == "healthy":
        return None
    if status == "dead":
        return "bucket_dead"
    if status is None:
        # 元数据整条缺失：记异常计数，但不制造全局停摆
        _count("bucket_unknown")
        logger.warning("[antiban] bucket metadata missing; traffic not blocked (see bucket_unknown)")
        return None
    if status == "degraded":
        until = meta.get("degraded_until")
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            return "bucket_degraded"
        if not math.isfinite(until):
            return "bucket_degraded"
        return "bucket_degraded" if until > time.time() else None
    # 记录了但状态不认识：显式拒绝，等 bucket.py 登记
    return "bucket_degraded"


def is_bucket_allowed(bucket_id: Optional[str]) -> bool:
    if not bucket_id:
        return True
    return bucket_ineligible_reason(bucket_id) is None


def bucket_denial_reason(bucket_id: Optional[str]) -> str:
    """拒绝原因标签。与判定分开：判定 fail closed，标签默认 degraded（可重试）。

    查不到桶元数据时也返回 bucket_degraded——调用方 monkeypatch 了
    is_bucket_allowed 的场景下没有真实桶，仍要给出一个可重试的 503 语义。
    """
    return bucket_ineligible_reason(bucket_id) or "bucket_degraded"


def is_token_dead(token: str) -> bool:
    return token in globals.antiban_dead_tokens


def mark_dead(token: str, reason: str = "") -> None:
    if not token:
        return
    reason = _normalize_dead_reason(reason)
    globals.antiban_dead_tokens[token] = {
        "reason": reason,
        "dead_at": int(time.time()),
    }
    try:
        from utils import store
        store.set_account_status(token, "dead")
    except Exception as e:  # the in-memory gate still fails closed
        logger.error(f"[antiban] failed to persist dead status: {type(e).__name__}")
    try:
        _persist_dead()
    except Exception as e:  # pragma: no cover
        logger.error(f"[antiban] failed to persist dead token: {type(e).__name__}")
    _count(f"mark_dead.{reason}")
    logger.error(f"[antiban] {anon_id(token)} marked dead: reason={reason}")


# 复活证据的新鲜度上限：store 里那条 healthy 判定必须来自**刚发生**的探针。
# 无限期的 healthy 行只证明「历史上健康过」，不构成放回流量的证据。
#
# 为什么这个上界不会把恢复卡死：号池探活是在**同一轮扫描里**先条件写入 healthy
# （store.apply_health_probe 写 status 与 last_health_check），紧接着调用本函数。
# 所以「能触发复活的那次写入」与复活之间没有 dwell 间隔——dwell 是探针在写入
# healthy 之前自己等满的。这个上界只会拒绝「与本轮无关的旧判定」。
_REVIVE_EVIDENCE_MAX_AGE_SECONDS = 300
# 允许的时钟偏移：判定时间戳落在未来超过这个量即视为不可信（否则一个坏掉的
# 未来时间戳会让证据永久新鲜）。
_REVIVE_EVIDENCE_CLOCK_SKEW_SECONDS = 60


def _has_fresh_probe_evidence(token: str) -> bool:
    """库里是否存在「刚由认证探针写入的 healthy 判定」。

    这是复活的第二把锁：调用方（号池探活）负责 dwell 与条件写，这里负责
    「没有证据就不放行」——revive_token 是公开原语，裸调用本身不携带任何证据。
    读不到（异常 / 没有记录 / 判定不新鲜 / 字段畸形）一律按无证据处理：
    复活失败是可重试的，把一个被封的号放回流量不是。
    """
    try:
        from utils import store
        account = store.get_account(token) or {}
    except Exception as e:
        # 只记异常类型：异常原文可能带上游/凭据片段
        logger.error(f"[antiban] revive evidence unreadable: {type(e).__name__}")
        return False
    if str(account.get("status") or "").strip().lower() != "healthy":
        return False
    checked_at = account.get("last_health_check")
    if isinstance(checked_at, bool) or not isinstance(checked_at, (int, float)):
        return False
    if not math.isfinite(float(checked_at)):
        return False
    age = time.time() - float(checked_at)
    return -_REVIVE_EVIDENCE_CLOCK_SKEW_SECONDS <= age <= _REVIVE_EVIDENCE_MAX_AGE_SECONDS


def revive_token(token: str, reason: str = "probe_recovered") -> bool:
    """Remove the legacy dead marker after the canonical probe transition.

    The caller owns the dwell gate; this function owns the evidence gate and
    refuses to revive without a *fresh* healthy verdict persisted by an
    authenticated probe.  A bare call carries no evidence, so it must not be
    able to put a restricted account back into routing.
    """
    if not token or token not in globals.antiban_dead_tokens:
        return False
    if not _has_fresh_probe_evidence(token):
        _count("revive.refused_no_evidence")
        logger.warning(
            f"[antiban] {anon_id(token)} revive refused: no fresh authenticated-probe verdict"
        )
        return False
    del globals.antiban_dead_tokens[token]
    try:
        _persist_dead()
    except Exception as e:  # pragma: no cover
        logger.error(f"[antiban] failed to persist dead removal: {type(e).__name__}")
    label = "probe_recovered" if reason == "probe_recovered" else "manual"
    _count(f"revive.{label}")
    logger.info(f"[antiban] {anon_id(token)} revived: reason={label}")
    return True


def reset_backoff(token: str) -> None:
    """账号退避等级归零（公开原语）。

    三态下等级只是**梯度游标**，不承载熔断语义：它决定「下一次 429 该等多久」，
    决定「现在还发不发请求」的是 CircuitState。因此归零等级不会让账号从 OPEN
    回到放行——那条边只存在于 HALF_OPEN → CLOSED（§4.1）。
    """
    with _state_lock:
        rec = _circuit_for(token)
        if rec is not None:
            rec.backoff_level = 0
        _account_backoff_level.pop(token, None)


def bump_backoff(token: str) -> int:
    """把等级推到下一级（封顶 MAX_LEVEL），返回新等级。

    保留为公开原语：等级是 §5.2 梯度的唯一输入，调用点（W2-B 的归因分支）
    需要「明确地推一级」这个动作本身可测、可复用。
    """
    with _state_lock:
        rec = _circuit_for(token, create=True)
        if rec is None:
            return 0
        rec.backoff_level = min(rec.backoff_level + 1, MAX_LEVEL)
        _sync_backoff_mirror(token, rec)
        return rec.backoff_level


# ---------------------------------------------------------------------------
# 账号维度三态熔断（CLOSED / OPEN / HALF_OPEN）
#
# 设计出处：ALGORITHM_ANTIBAN.md §4.1（状态机与转移条件）、§4.3（准入门控顺序）、
# §4.4（响应归因）、§5.2（退避梯度）、§8（不变量 1 / 3 / 4 / 8）。
#
# 时间只有两个来源：`cooldown` 的 next_available（退避下界）与 time.time()
# （窗口与 dwell）。状态机自己不做等待，也不引入第二个时钟。
#
# 对外分三类：
#   写路径（响应归因）handle_response_error / handle_response_success
#   结算              maybe_open_halfopen
#   读路径（只读）    circuit_state / snapshot_circuit_state
#   准入钩子          admission_gate / release_probe（§4.3 的门控，W3-B 接入 guard）
# ---------------------------------------------------------------------------

# 退避梯度（§5.2）：CIRCUIT_429_COOLDOWN × 2^level，MAX_LEVEL 封顶，不再无限翻倍。
MAX_LEVEL = 2

# 参数默认值。W3-A 才把下面四个名字写进 configs.py 与 .env.example；在那之前
# 用兼容读法取默认值——参数不存在时行为必须等于设计里的默认值，而不是 AttributeError。
DEFAULT_OPEN_THRESHOLD = 3      # CIRCUIT_OPEN_THRESHOLD：open_window_s 内的累计次数阈值
DEFAULT_OPEN_WINDOW_S = 60      # CIRCUIT_OPEN_WINDOW_S：累计窗口（滑动）
DEFAULT_MIN_DWELL_S = 15        # CIRCUIT_MIN_DWELL_S：探针成功后的观察窗口
DEFAULT_429_COOLDOWN_S = 900    # CIRCUIT_429_COOLDOWN：梯度基数（level 0）
DEFAULT_CHALLENGE_COOLDOWN_S = 3600  # CIRCUIT_CHALLENGE_COOLDOWN_S：挑战族独立常量


class CircuitState(Enum):
    """账号熔断态。`value` 就是日志、指标与面板里出现的字面量。"""

    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass
class _AccountCircuit:
    """一个账号的熔断状态。

    error_ts      累计池里错误的时间戳（只有 {429, auth_invalid} 进池子）。
                  窗口是滑动的：判定前先把窗口外的丢掉（§4.1）。
    backoff_level 梯度游标（0..MAX_LEVEL）。OPEN 时它的值决定重新武装的时长。
    probe_*       HALF_OPEN 的探针占用与成功时刻。dwell 从**探针成功那一刻**起算，
                  不从进入 HALF_OPEN 起算（否则「等满 15 秒」可以被一次早到的
                  失败响应骗过去）。
    """

    state: CircuitState = CircuitState.CLOSED
    error_ts: Deque[float] = field(default_factory=deque)
    backoff_level: int = 0
    last_error_kind: str = ""
    opened_at: float = 0.0
    halfopen_at: float = 0.0
    probe_in_flight: bool = False
    probe_owner: Optional[object] = field(default=None, repr=False)
    probe_succeeded_at: Optional[float] = None


def _cfg_int(name: str, default: int) -> int:
    """读整数配置：名字不存在或值畸形都退回设计默认值（畸形值不得让熔断失效）。"""
    try:
        return int(getattr(configs, name, default))
    except (TypeError, ValueError):
        return default


def _cfg_float(name: str, default: float) -> float:
    try:
        value = float(getattr(configs, name, default))
    except (TypeError, ValueError):
        return float(default)
    return value if math.isfinite(value) and value >= 0 else float(default)


def current_backoff_seconds(level: int) -> int:
    """§5.2 的梯度值：`CIRCUIT_429_COOLDOWN × 2^level`，封顶于 MAX_LEVEL。

    取**递增之前**的等级：第一次 429 是 level 0 → 900s，第二次 1800s，第三次起 3600s。
    """
    try:
        lvl = int(level)
    except (TypeError, ValueError):
        lvl = 0
    return _cfg_int("circuit_429_cooldown", DEFAULT_429_COOLDOWN_S) * (2 ** max(0, min(lvl, MAX_LEVEL)))


def _http_date_seconds(text: str) -> float:
    """RFC 9110 §10.2.3 的 HTTP-date → 距现在的秒数。不可解析 → 0。"""
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if when is None:
        return 0.0
    if when.tzinfo is None:
        # IMF-fixdate 带 GMT；没有时区的日期按 UTC 解释，不按本机时区
        when = when.replace(tzinfo=timezone.utc)
    try:
        return (when - datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return 0.0


def parse_retry_after(headers: Optional[Mapping]) -> int:
    """上游 `Retry-After` → 秒数；读不到 / 不可用 → 0（§5.1）。

    两种合法形式都解析：`delay-seconds` 直接取数；`HTTP-date` 与当前时间求差。
    过期日期、负值、非法格式、头不存在一律按 0——**解析失败不是错误**，不阻断
    响应处理，只是这一次退回梯度值。返回值向上取整，保证「不小于上游给的等待时间」
    （§0 决策 2：Retry-After 是硬下界）。

    header 名大小写不敏感（RFC 9110 §5.1）：调用方常传 httpx 规范化后的小写键，
    两种写法都要认。headers 不是映射（None / 别的对象）同样按 0。
    """
    if not headers:
        return 0
    try:
        items = headers.items()
    except AttributeError:
        return 0
    raw = None
    for key, value in items:
        if str(key).strip().lower() == "retry-after":
            raw = value
            break
    if raw is None:
        return 0
    text = str(raw).strip()
    if not text:
        return 0
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        seconds = _http_date_seconds(text)
    if not math.isfinite(seconds) or seconds <= 0:
        return 0
    return int(math.ceil(seconds))


def _circuit_for(token: str, create: bool = False) -> Optional["_AccountCircuit"]:
    if not token:
        return None
    token = durable_state.key(token)
    rec = _account_circuits.get(token)
    if rec is None:
        saved = durable_state.read(token, 'circuit')
        if saved:
            rec = _AccountCircuit()
            rec.state = CircuitState(saved.get('state', 'CLOSED'))
            rec.backoff_level = saved.get('level', 0)
            rec.last_error_kind = saved.get('reason', '')
            rec.opened_at = saved.get('opened_at', 0)
            rec.error_ts.extend(saved.get('errors', []))
            # No lease survives restart. HALF_OPEN needs one fresh probe.
            _account_circuits[token] = rec
    if rec is None and create:
        rec = _AccountCircuit()
        _account_circuits[token] = rec
    return rec


def _save_circuit(token, rec):
    durable_state.write(token, 'circuit', {
        'state': rec.state.value, 'level': rec.backoff_level,
        'reason': rec.last_error_kind, 'opened_at': rec.opened_at,
        'errors': list(rec.error_ts),
    })


def _current_level(token: str) -> int:
    """当前梯度等级（未知 token → 0）。"""
    rec = _circuit_for(token) if token else None
    return rec.backoff_level if rec is not None else 0


def _sync_backoff_mirror(token: str, rec: "_AccountCircuit") -> None:
    """把等级镜像到 `_account_backoff_level`（向后兼容的派生视图）。

    真相在 `_AccountCircuit`；这个字典只是让既有的 `clear()` / `get()` 读法继续工作。
    0 级不写键：夹具里「清空后读不到」与「等级归零后读不到」必须是同一个结论。
    """
    _save_circuit(token, rec)
    token = durable_state.key(token)
    if rec.backoff_level:
        _account_backoff_level[token] = rec.backoff_level
    else:
        _account_backoff_level.pop(token, None)


def _window_count(rec: "_AccountCircuit", now: float, window_s: float) -> int:
    """窗口内的错误次数。**只数不删**——读路径不得改变状态。"""
    cutoff = now - window_s
    return sum(1 for ts in rec.error_ts if ts > cutoff)


def _prune_window(rec: "_AccountCircuit", now: float) -> None:
    """丢掉滑出窗口的错误时间戳（只在写路径调用）。"""
    cutoff = now - _cfg_float("circuit_open_window_s", DEFAULT_OPEN_WINDOW_S)
    while rec.error_ts and rec.error_ts[0] <= cutoff:
        rec.error_ts.popleft()


def _arm_open(token: str, rec: "_AccountCircuit", now: float, reason: str) -> None:
    """保证 OPEN 期间有一个未到期的退避（§4.3：`Retry-After = next_available - now`）。

    只补**下限**，不覆盖更长的退避：429 分支已经按 max(上游 Retry-After, 梯度) 延长过
    时，这里再延长一次就是把上游给出的硬下界改小。下限是当前梯度值——「按当前梯度
    重新武装」在 §4.1 的 HALF_OPEN → OPEN 转移里是明文要求。
    """
    floor = current_backoff_seconds(rec.backoff_level)
    if floor <= 0:
        return
    if cooldown.get_next_available(token) >= now + floor:
        return
    cooldown.extend_cooldown(token, floor, reason=reason)


def _open_account(token: str, reason: str, now: float) -> None:
    """转 OPEN（幂等）。reason 是分类枚举，只进指标与日志。"""
    with _state_lock:
        rec = _circuit_for(token, create=True)
        if rec is None:
            return
        if rec.state is not CircuitState.OPEN:
            # 有界事件族：reason 来自 classify_response_error 的枚举
            _count(f"{EVENT_CIRCUIT_OPEN}.{reason}")
            logger.warning(f"[antiban] circuit OPEN {anon_id(token)} reason={reason}")
        rec.state = CircuitState.OPEN
        rec.opened_at = now
        rec.halfopen_at = 0.0
        rec.probe_in_flight = False
        rec.probe_owner = None
        rec.probe_succeeded_at = None
        rec.last_error_kind = reason
        _arm_open(token, rec, now, reason)
        _save_circuit(token, rec)


def _close_account(token: str, rec: "_AccountCircuit") -> None:
    """HALF_OPEN → CLOSED：探针成功且 dwell 已满（§4.1）。

    错误计数在**这一条边**上清零（§4.1：只有 HALF_OPEN → CLOSED 才清零），
    等级一并归零：恢复的号不该背着一个已经证明不成立的梯度继续受罚。
    """
    rec.state = CircuitState.CLOSED
    rec.error_ts.clear()
    rec.backoff_level = 0
    rec.probe_in_flight = False
    rec.probe_owner = None
    rec.probe_succeeded_at = None
    rec.opened_at = 0.0
    rec.halfopen_at = 0.0
    _sync_backoff_mirror(token, rec)
    _count(EVENT_CIRCUIT_CLOSED)
    logger.info(f"[antiban] circuit CLOSED {anon_id(token)} probe recovered")


def _note_account_error(token: str, reason: str, now: float) -> None:
    """把一次速率类错误计入累计池，必要时转 OPEN（§4.1）。

    CLOSED → OPEN：窗口内累计达阈值。
    HALF_OPEN → OPEN：探针失败（探针拿到 4xx/5xx 即失败，不必再凑阈值——
    探针本来就是唯一的证据，它失败了就没有第二个）。
    """
    if reason not in _ACCUMULATING_REASONS:
        # 累计池只收速率类信号：调用点写错时这里挡住，而不是悄悄把 challenge
        # 也算成「再来两次」。
        return
    with _state_lock:
        rec = _circuit_for(token, create=True)
        if rec is None:
            return
        rec.last_error_kind = reason
        rec.error_ts.append(now)
        _prune_window(rec, now)
        if reason == REASON_RATE_LIMIT:
            # 速率类信号命中一次就推一级（§4.4 的 `backoff_level = min(level + 1, MAX)`）
            rec.backoff_level = min(rec.backoff_level + 1, MAX_LEVEL)
            _sync_backoff_mirror(token, rec)
        if rec.state is CircuitState.HALF_OPEN:
            _count(EVENT_PROBE_FAIL)
            _open_account(token, reason, now)
            return
        if rec.state is CircuitState.CLOSED:
            if _window_count(rec, now, _cfg_float("circuit_open_window_s", DEFAULT_OPEN_WINDOW_S)) >= _cfg_int(
                "circuit_open_threshold", DEFAULT_OPEN_THRESHOLD
            ):
                _open_account(token, reason, now)


def _note_probe_failure(token: str, reason: str, now: float) -> None:
    """HALF_OPEN 的探针拿到失败响应 → 回 OPEN（§4.1）。其余状态下是 no-op。"""
    with _state_lock:
        rec = _circuit_for(token) if token else None
        if rec is None or rec.state is not CircuitState.HALF_OPEN:
            return
        _count(EVENT_PROBE_FAIL)
        _open_account(token, reason, now)


def maybe_open_halfopen(token: str) -> CircuitState:
    """状态机结算入口（幂等）。两类转移在这里发生：

      OPEN      → HALF_OPEN  `next_available` 已过（§4.1）
      HALF_OPEN → CLOSED     探针 2xx 且持续 `min_dwell_s` 无错（§4.1）

    结算不写死在某一层：准入路径（W3-B）、响应归因与显式结算都调用它，调用方不需要
    自己判断时间——「结算」就是「按现在的时间重算状态」。

    OPEN also waits for outstanding leases, including retired semaphore generations.
    """
    if not configs.enable_antiban or not token:
        return circuit_state(token)

    now = time.time()
    with _state_lock:
        rec = _circuit_for(token)
        if rec is None:
            return CircuitState.CLOSED
        if rec.state is CircuitState.OPEN:
            if cooldown.get_next_available(token) <= now and concurrency.in_flight(token) == 0:
                rec.state = CircuitState.HALF_OPEN
                rec.halfopen_at = now
                rec.probe_in_flight = False
                rec.probe_succeeded_at = None
                _save_circuit(token, rec)
                _count(EVENT_CIRCUIT_HALFOPEN)
                logger.info(f"[antiban] circuit HALF_OPEN {anon_id(token)}: sending one probe")
            return rec.state
        if rec.state is CircuitState.HALF_OPEN and rec.probe_succeeded_at is not None:
            dwell = _cfg_float("circuit_min_dwell_s", DEFAULT_MIN_DWELL_S)
            if now - rec.probe_succeeded_at >= dwell:
                _close_account(token, rec)
        return rec.state


def circuit_state(token: str) -> CircuitState:
    """账号熔断态（只读，不改状态）。未知 token → CLOSED：从未熔断就是正常态。"""
    rec = _circuit_for(token) if token else None
    return rec.state if rec is not None else CircuitState.CLOSED


def snapshot_circuit_state(token: str) -> Dict[str, Any]:
    """账号熔断态的只读快照。用途：准入诊断、运维面板、用户侧状态可视（W4-A）。

    返回固定形状（未知 token 也返回同一组键，值全是干净态），因此消费方不需要
    处理「键不存在」与「值正常」两种分支：

      state / error_count / backoff_level / next_available / last_error_kind

    不含任何凭据：token 只作为键使用，不进返回值；last_error_kind 是分类枚举。
    """
    snap: Dict[str, Any] = {
        "state": CircuitState.CLOSED.value,
        "error_count": 0,
        "backoff_level": 0,
        "next_available": float(cooldown.get_next_available(token)) if token else 0.0,
        "last_error_kind": "",
    }
    rec = _circuit_for(token) if token else None
    if rec is None:
        return snap
    now = time.time()
    with _state_lock:
        snap["state"] = rec.state.value
        snap["error_count"] = _window_count(
            rec, now, _cfg_float("circuit_open_window_s", DEFAULT_OPEN_WINDOW_S)
        )
        snap["backoff_level"] = rec.backoff_level
        snap["last_error_kind"] = rec.last_error_kind
    return snap


def _known_tokens() -> List[str]:
    """熔断快照的枚举口径：号池里的账号 ∪ 有熔断记录的账号。

    只数「有记录的」会让面板悄悄丢掉所有健康号——分母消失后，「0 个 OPEN」与
    「一个号都没在跑」画成同一张图（§4.1 的总览要能数出 23 个 CLOSED）。
    只数号池又会漏掉已被移出池子、但仍在冷却里的账号。
    """
    seen = set()
    out: List[str] = []
    for source in (getattr(globals, "token_list", None) or [], list(_account_circuits)):
        for token in list(source):
            identity = durable_state.key(token)
            if token and identity not in seen:
                seen.add(identity)
                out.append(token)
    return out


def snapshot_all_circuit_states() -> List[Dict[str, Any]]:
    """全部已知账号的熔断快照（``INTERFACE_DESIGN.md`` §7 的账号一侧）。

    每条：``anon_id`` / state / backoff_level / next_available / last_error_kind。
    未知/未熔断的账号读作 CLOSED（每个已知账号一条，键集合不随输入增长）。

    **只读**：不改熔断态、不动冷却、不建记录、不加计数；连续调用逐字节相同。
    账号只以不可逆摘要出现（§5.8），token 本身不进返回值。顺序按摘要排——面板与
    运维读同一份数据时不该每次拿到不同顺序。
    """
    rows: List[Dict[str, Any]] = []
    with _state_lock:
        for token in _known_tokens():
            rec = _circuit_for(token)
            rows.append({
                "anon_id": anon_id(token),
                "state": rec.state.value if rec is not None else CircuitState.CLOSED.value,
                "backoff_level": rec.backoff_level if rec is not None else 0,
                "next_available": float(cooldown.get_next_available(token)),
                "last_error_kind": rec.last_error_kind if rec is not None else "",
            })
    rows.sort(key=lambda row: row["anon_id"])
    return rows


def admission_gate(token: str) -> Tuple[Optional[str], int, Optional[object]]:
    """Return denial, retry delay and an opaque request-owned probe claim.

    The claim must be supplied to release_probe; a token alone cannot identify
    the owner across OPEN/HALF_OPEN generations. Successful probes reserve the
    observation window until dwell settles, without issuing another probe.
    """
    if not configs.enable_antiban or not token:
        return (None, 0, None)
    now = time.time()
    with _state_lock:
        rec = _circuit_for(token)
        if rec is None:
            return (None, 0, None)
        if rec.state is CircuitState.OPEN:
            remaining = int(math.ceil(cooldown.get_next_available(token) - now))
            return ("cooldown", max(remaining, 0), None)
        if rec.state is CircuitState.HALF_OPEN:
            if rec.probe_in_flight or rec.probe_succeeded_at is not None:
                return ("bucket_degraded", 0, None)
            rec.probe_in_flight = True
            rec.probe_owner = object()
            return (None, 0, rec.probe_owner)
        return (None, 0, None)


def owns_probe(token: str, owner: Optional[object]) -> bool:
    """Check a claim after an asynchronous admission wait."""
    with _state_lock:
        rec = _circuit_for(token)
        return bool(
            owner is not None and rec is not None
            and rec.state is CircuitState.HALF_OPEN
            and rec.probe_in_flight and rec.probe_owner is owner
        )


def release_probe(token: str, owner: Optional[object] = None) -> None:
    """Release only the supplied claim; stale and ownerless cleanup are no-ops."""
    if not token or owner is None:
        return
    with _state_lock:
        rec = _circuit_for(token)
        if rec is not None and rec.probe_owner is owner:
            rec.probe_in_flight = False
            rec.probe_owner = None


def _cooldown_bucket_accounts(bucket_id: str, seconds: int, reason: str) -> None:
    """IP 桶降级时，给桶内所有账号加一次冷却延长，避免下次还用该桶相关账号立刻命中。"""
    meta = _bucket.get_bucket_meta(bucket_id)
    for token in meta.get("accounts", []):
        cooldown.extend_cooldown(token, seconds, reason=reason)


def classify_response_error(status_code: int, detail) -> str:
    """把上游错误归一成枚举。detail 只读不留存。

    判定顺序（先硬证据后正文标记，避免正文里的词把状态码结论吃掉）：
      1. 429 / rate-limit——状态码本身就是频控证据；
      2. 401 + invalid_grant|unauthorized——凭据失效，走 refresh 恢复路径；
      3. 正文标记（挑战族 / 账号停用 / 账号不可用）；
      4. banned；5. 5xx；其余 unclassified（仍可计数，不猜类别）。

    状态类规则排在标记之前：正文里恰好提到某个标记词，不足以覆盖「这是一个 429 /
    一个 invalid_grant」这种更硬的证据。反之标记要求 403 而未满足时**跳过该标记
    继续往下找**，不是就地放弃：否则 401 + "turnstile ... account unavailable"
    会在 turnstile 处停住，永远看不到后面那个更明确的账号状态标记。
    """
    if status_code < 400:
        return REASON_UNCLASSIFIED
    detail_str = (str(detail) if detail is not None else "").lower()
    if status_code == 429 or "rate-limit" in detail_str:
        return REASON_RATE_LIMIT
    if status_code == 401 and ("invalid_grant" in detail_str or "unauthorized" in detail_str):
        return REASON_AUTH_INVALID
    for marker, reason, requires_403 in _CLASSIFY_MARKERS:
        if marker not in detail_str:
            continue
        if requires_403 and status_code != 403:
            continue
        return reason
    if 500 <= status_code < 600:
        return REASON_UPSTREAM_5XX
    return REASON_UNCLASSIFIED


# ---------------------------------------------------------------------------
# 429 归因（ALGORITHM_ANTIBAN.md §5）
#
# 三种限流的应对动作不同，必须分开。只有**单响应可判定**的两个作用域在这里：
#   account  这个号的速率限制     → 只退避这个号，节点照常服务
#   node     这个出口被限         → 降级节点，账号不背这个锅
#   endpoint 仅某个 path_coarse 被限 → 需要跨请求聚合，阈值与窗口未定（§7 阶段二），
#            本轮签名里有意的省略：handle_response_error 不收 path_coarse。
# ---------------------------------------------------------------------------

SCOPE_ACCOUNT = "account"
SCOPE_NODE = "node"

# §5 判定表的信号词表。顺序即优先级：**先账号后节点**，最后是保守默认。
# 这些串是上游正文里的机器标记，不是自然语言——同一响应同时带上两者时归 account
# （「宁可多等一个号，也不误判成节点问题后继续向同一节点打流量」，§5）。
_429_ACCOUNT_SIGNALS = ("rate_limited", "chat_limit", "message_cap")
_429_NODE_SIGNALS = ()  # Generic 429 is not evidence of a failed exit node.


def classify_429(headers: Optional[Mapping], detail) -> str:
    """429 的作用域归因（§4.4 的 `scope = classify_429(headers, detail)`）。

    headers 是 §4.4 签名的一部分，但**当前不参与判定**，这不是遗漏：§5 里唯二的
    两个非正文信号（「同一 bucket 多账号同时 429」与端点聚合）都需要跨账号 / 跨请求
    状态，阈值与窗口未规定（§7 把端点维度列为未排期）。在没有依据的情况下从 headers
    里猜一个作用域信号，等于把归因变成一个不可复现的启发式。等聚合状态落地时，
    信号从这条入参进来，签名不必再改一次。

    detail 只用于匹配信号词，匹配结果是作用域枚举——原文不进日志/指标。

    保守默认：**认不出来就归 account**（§5）。宁可多等一个号，也不误判成节点问题后
    继续向同一节点打流量；反过来（把账号限流当成节点故障）的代价是整桶账号一起退服。
    """
    text = (str(detail) if detail is not None else "").lower()
    for signal in _429_ACCOUNT_SIGNALS:
        if signal in text:
            return SCOPE_ACCOUNT
    for signal in _429_NODE_SIGNALS:
        if signal in text:
            return SCOPE_NODE
    return SCOPE_ACCOUNT


def handle_response_error(
    token: str,
    bucket_id: Optional[str],
    status_code: int,
    detail,
    headers: Optional[Mapping] = None,
) -> str:
    """分类并执行降载动作，返回分类枚举（供调用方做匿名诊断）。

    headers 是上游响应头（§4.4 的签名）：`Retry-After` 是下一次可用时刻的**硬下界**
    （§0 决策 2 / §8 不变量 1），缺失或不可解析时按 0 处理并退回梯度值。
    """
    if not configs.enable_antiban:
        return REASON_UNCLASSIFIED

    reason = classify_response_error(status_code, detail)
    _count(reason, status_code)
    now = time.time()

    # 人工验证（PoW / Turnstile / Arkose）→ 账号退服 + **单次即 OPEN**（§4.1 裁定）。
    # 不参与累计：它是「账号已进入人工处置流程」这一性质不同的信号，要求它「再来
    # 两次才算数」正好违反 §0 决策 4（出现挑战即退服，不自动重试）。
    if reason in _CHALLENGE_REASONS:
        if token:
            challenge_cooldown = _cfg_int(
                "circuit_challenge_cooldown_s", DEFAULT_CHALLENGE_COOLDOWN_S
            )
            cooldown.extend_cooldown(token, challenge_cooldown, reason=reason)
            _open_account(token, reason, now)
        return reason

    # 账号暂时不可用：账号级信号，只退避不改熔断态（§4.4 的 403 分支只写了挑战族）
    if reason == REASON_ACCOUNT_UNAVAILABLE:
        if token:
            cooldown.extend_cooldown(token, configs.circuit_403_cooldown, reason=reason)
            _note_probe_failure(token, reason, now)
        return reason

    # 频控 → 先按时长算下界，再按 §5 判作用域（§4.4 / §8 不变量 1 与 7）。
    #
    # retry_after 在作用域分支**之前**算好，两个分支共用同一个下界：上游给的等待时间
    # 是硬下界（§0 决策 2 / §8 不变量 1），梯度值只能把它抬高，不能压低；而节点降级
    # 没有自己的固定时长，它就是 `degrade_bucket(bucket_id, retry_after)`（§4.4）。
    # 梯度取递增**之前**的等级，所以第一次 429 是 level 0 的时长。
    if reason == REASON_RATE_LIMIT:
        level = _current_level(token)
        upstream_s = parse_retry_after(headers)
        gradient_s = current_backoff_seconds(level)
        retry_after = max(upstream_s, gradient_s)
        _count(f"{EVENT_RETRY_AFTER_WINNER}.{'upstream' if upstream_s > gradient_s else 'gradient'}")
        scope = classify_429(headers, detail)
        _count(f"{EVENT_429_SCOPE}.{scope}")

        if scope == SCOPE_NODE:
            # 出口被限，不是这个号的错：只降级节点，账号的 backoff_level 与冷却都不动
            # （§8 不变量 7）。升等级会让这个号换个出口之后仍然被罚——它本来没有犯错。
            if bucket_id:
                _bucket.degrade_bucket(bucket_id, retry_after)
                _count(f"{EVENT_BUCKET_DEGRADED}.{REASON_RATE_LIMIT}")
                # 节点标识走摘要：bucket_id 的字面量是 `bkt::{proxy_url}`，而
                # proxy_url 内嵌 user:pass（§6：日志不含代理凭据）。
                logger.warning(
                    f"[antiban] bucket {anon_id(bucket_id)} degraded for {retry_after}s "
                    f"scope={SCOPE_NODE} reason={REASON_RATE_LIMIT}"
                )
            return reason

        if token:
            cooldown.extend_cooldown(token, retry_after, reason=REASON_RATE_LIMIT)
            _note_account_error(token, reason, now)
        return reason

    # 刷新凭据失效 → error_token_list（refreshToken 流程会尝试恢复）。
    # 它也进累计池：连续凭据失败与连续频控一样，说明这个号该停下来（§4.1）。
    if reason == REASON_AUTH_INVALID:
        if token:
            if token not in globals.error_token_list:
                globals.error_token_list.append(token)
                globals.persist_error_tokens()
        return reason

    # 账号停用/封禁 → 永久黑名单。只记枚举，不记上游原文
    if reason == REASON_ACCOUNT_DEAD:
        mark_dead(token, REASON_ACCOUNT_DEAD)
        return reason

    # 其他 5xx：不立即降级，但轻度退避（避免风暴），同时结算探针失败
    if reason == REASON_UPSTREAM_5XX:
        if token:
            cooldown.extend_cooldown(token, 30, reason=REASON_UPSTREAM_5XX)
            _note_probe_failure(token, reason, now)
        return reason

    # 其余 4xx/5xx：不改变账号的退避等级，但仍然是探针失败的证据（§4.1）
    if token and status_code >= 400:
        _note_probe_failure(token, reason, now)
    return reason


def handle_response_success(token: str) -> None:
    """200 成功：熔断器的结算（§4.4 的 200 分支）。

    节奏前移由调用方（`cooldown.record_request`）负责，这里只管熔断态：

      CLOSED      等级归零：下一次 429 重新从第一级开始
      HALF_OPEN   记下探针成功时刻；dwell 满才转 CLOSED（由 maybe_open_halfopen 结算）
      OPEN        什么都不做。§4.1 没有 OPEN → CLOSED 这条边：一次 200 不足以证明
                  这个号已经可用，恢复必须经过探针，否则「偶发成功」就能绕过熔断。
    """
    if not configs.enable_antiban or not token:
        return
    now = time.time()
    with _state_lock:
        rec = _circuit_for(token)
        if rec is None or rec.state is CircuitState.OPEN:
            return
        if rec.state is CircuitState.HALF_OPEN:
            if rec.probe_succeeded_at is None:
                rec.probe_succeeded_at = now
                _count(EVENT_PROBE_SUCCESS)
                logger.info(f"[antiban] circuit probe succeeded {anon_id(token)}: awaiting dwell")
            return
        if rec.backoff_level:
            rec.backoff_level = 0
            _sync_backoff_mirror(token, rec)


def handle_network_error(token: str, bucket_id: Optional[str], error_kind: str = "") -> None:
    """M3: 网络层错误（连接被拒/超时/DNS 失败）连续 N 次 → 标记代理桶不健康。

    与 handle_response_error 区分：那是 HTTP 状态码，这是 transport 失败。
    error_kind 是调用方的 `type(e).__name__`（任意文本），先归一到枚举再入
    指标与日志：未注册的值一律 other，既封住基数也封住文本泄漏面。

    计数与降级分开：计数属于「发生了什么」，降级属于「拿哪条出口补偿」。
    号还没绑桶时（严格绑定下会被准入层拒绝，但已绑桶的号也可能在分配失败时
    落到这里）没有出口可降级，**但失败本身必须被计数**——否则「绑不上桶的号
    在一个打不出去的出口上连续失败」在指标里完全不可见，正好是最该看见的一段。
    """
    if not configs.enable_antiban:
        return
    kind = normalize_network_kind(error_kind)
    _count(f"{REASON_NETWORK}.{kind}")
    _note_probe_failure(token, REASON_NETWORK, time.time())
    if not bucket_id:
        return
    count = _bucket_network_errors.get(bucket_id, 0) + 1
    _bucket_network_errors[bucket_id] = count
    if count >= _NETWORK_ERROR_THRESHOLD:
        _bucket.degrade_bucket(bucket_id, _NETWORK_ERROR_COOLDOWN)
        _cooldown_bucket_accounts(bucket_id, _NETWORK_ERROR_COOLDOWN, REASON_NETWORK)
        _bucket_network_errors[bucket_id] = 0
        _count(f"{EVENT_BUCKET_DEGRADED}.{REASON_NETWORK}")
        logger.warning(
            f"[antiban] bucket degraded after {_NETWORK_ERROR_THRESHOLD}x network errors "
            f"reason={REASON_NETWORK} kind={kind}"
        )


def reset_network_errors(bucket_id: Optional[str]) -> None:
    """成功响应后清空网络错误计数。"""
    if bucket_id and bucket_id in _bucket_network_errors:
        _bucket_network_errors.pop(bucket_id, None)


async def scheduled_heal() -> None:
    """定时任务入口：由 APScheduler 调用。

    只自愈 bucket（代理层，可观测且可逆）。死号**不**在此自动复活：
    复活需要「认证探针成功 + dwell 窗口」，走号池的 fleet_health 路径
    （`fleet_health.check_account` → `revive_token`），不是靠定时器无条件翻回来。
    """
    restored = _bucket.heal_buckets()
    if restored:
        logger.info(f"[antiban] scheduled_heal restored {restored} bucket(s)")
