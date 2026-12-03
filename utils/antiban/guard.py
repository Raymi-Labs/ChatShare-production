"""Chat admission, execution capacity, feature recovery and exit protection."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import hashlib
import math
import os
import time

from fastapi import HTTPException

from utils import configs
from utils.antiban import protection, account_risk, bucket, circuit, concurrency, cooldown, fingerprint, geo
from utils.Logger import logger

# ---------------------------------------------------------------------------
# 拒绝原因 → 对外表达
#
# 一次拒绝回答两个问题，它们的消费者不同，因此分开表达：
#
#   1. **是不是失败**：HTTP 状态码。这是既有契约，本表**一个状态码都不改**——
#      按 503 重试、按 403 换号的调用方代码不会因为本次改动而改变行为。
#   2. **属于哪一类**：category（粗粒度，描述「哪一层、该做什么」）与 reason
#      （细粒度枚举）。它们随结构化 detail、响应头与匿名指标下发。
#
# 为什么必须分类：把 5 种拒绝原因全压成 503，等于告诉调用方「这些是同一件事」。
# Envoy 用 `split_external_local_origin_errors` 明确解决过同一个问题，并把「默认
# 不区分」写进文档作为局限——它会把「连接超时 ×2 + 上游 500」算成同一个计数 3，
# 也就是一次出口抖动会加速上游错误的熔断判定。本层的事故（三个账号静默失效数日）
# 正是这个默认模式的代价：任何区分都看不出来。
#
# 分类不作为状态码的替代品：调用方只看状态码时，行为与改动前逐字一致。
# ---------------------------------------------------------------------------

# 类别枚举（有界）。命名沿用「哪一层出的问题 + 该做什么」这一口径。
CATEGORY_CREDENTIAL_INVALID = "credential_invalid"  # 账号/凭据已不可用，换号
CATEGORY_ACCOUNT_THROTTLED = "account_throttled"    # 账号被限流，等窗口
CATEGORY_ACCOUNT_BUSY = "account_busy"              # 该号在本进程槽位已满
CATEGORY_EXIT_UNAVAILABLE = "exit_unavailable"      # 这个号没有可用的出口
CATEGORY_EXIT_DEGRADED = "exit_degraded"            # 出口在恢复窗口内
CATEGORY_UNCLASSIFIED = "unclassified"              # 表外原因，见 denial_class()


@dataclass(frozen=True)
class DenialClass:
    """一个拒绝原因的对外表达。

    status               既有 HTTP 状态码。分类不改变它。
    category             有界类别，供调用方与面板做粗粒度分档。
    retry_same_account   同一个号稍后重试是否可能成功。它是**新增信息**，不是对
                         状态码的重新解释：403/503 的既有语义不受它影响。
                         例：出口已被移除（bucket_dead）是 503（换号可解），
                         但重试同一个号不会成功，因此这里为 False。
    """

    reason: str
    status: int
    category: str
    retry_same_account: bool


_DENIAL_CLASSES: Tuple[DenialClass, ...] = (
    # 403：这个号别再试了，重试只会加重风险（已熔断为死号）。
    DenialClass("account_dead", 403, CATEGORY_CREDENTIAL_INVALID, False),
    # 503：账号暂时不可用，换号重试有意义。
    DenialClass("bucket_dead", 503, CATEGORY_EXIT_UNAVAILABLE, False),
    DenialClass("bucket_degraded", 503, CATEGORY_EXIT_DEGRADED, True),
    DenialClass("cooldown", 503, CATEGORY_ACCOUNT_THROTTLED, True),
    DenialClass("concurrency", 503, CATEGORY_ACCOUNT_BUSY, True),
    # 严格绑定要求每个号有一个固定出口；分不到桶时这个请求没有任何绑定保证。
    # 503 而不是 403：问题在容量与出口，换号/等桶恢复都可能成功。
    DenialClass("no_healthy_bucket", 503, CATEGORY_EXIT_UNAVAILABLE, True),
)

DENIAL_CLASSES: Dict[str, DenialClass] = {c.reason: c for c in _DENIAL_CLASSES}

# 表外原因（本层代码里不该出现）归一到这一项。计数键必须是有界枚举——Prometheus
# 标签不能由任意字符串填充——但原值仍会出现在日志里，运维不会因此失明。
#
# retry_same_account=True 是刻意的取值：表外原因的状态码仍是 503（「重试是被允许的
# 策略」），分类信息不得让一次未知拒绝看起来比一次可重试拒绝更绝望。
UNCLASSIFIED_DENIAL = DenialClass("unclassified", 503, CATEGORY_UNCLASSIFIED, True)

# 对外暴露的词表全在这里定义：指标快照零填充后键集合是**常量**，不随输入变化。
# unclassified 也占一个固定的位置——「表外原因出现了几次」本身就是要看的信号。
BOUNDED_DENIAL_REASONS: Tuple[str, ...] = tuple(
    c.reason for c in _DENIAL_CLASSES
) + (UNCLASSIFIED_DENIAL.reason,)

DENIAL_CATEGORIES: Tuple[str, ...] = tuple(
    dict.fromkeys(c.category for c in _DENIAL_CLASSES)
) + (CATEGORY_UNCLASSIFIED,)

# 向后兼容：既有调用方按「原因 → 状态码」的字典使用本层结论。
DENIAL_STATUS: Dict[str, int] = {c.reason: c.status for c in _DENIAL_CLASSES}

# 对外响应头。分类要能被不解析响应体的调用方读到（日志、代理、只记状态码的
# 客户端）。Retry-After 是标准头，只在「等多久」有确切答案时下发。
HEADER_DENIAL_CATEGORY = "X-Antiban-Denial-Category"
HEADER_DENIAL_REASON = "X-Antiban-Denial-Reason"
HEADER_RETRY_AFTER = "Retry-After"

# 拒绝 detail 的稳定机器码。原本也是给调用方看的字符串前缀，这里保留同一说法。
DENIAL_ERROR_CODE = "account_unavailable"

# 匿名诊断：只按原因/类别计数与记录时间，不记录 token、代理或任何凭据。
_admission_denials: Dict[str, int] = {}
_admission_denials_by_category: Dict[str, int] = {}
_admission_attempts = 0
_admission_denied_total = 0
_admission_first_seen: Dict[str, float] = {}
_admission_last_seen: Dict[str, float] = {}

# 账号的匿名标识（不可逆摘要）。token 前缀不算脱敏，禁止入日志。
anon_id = concurrency.anon_id

# ---------------------------------------------------------------------------
# 部署形态与共享协调
#
# 并发租约和单探针所有权属于进程内状态；异常冷却与熔断事实另存 SQLite。
# 单进程时它们就是全局真相；多 Worker 时每个 Worker 各持一份，于是
# 「每号并发上限 N」的实际效果是 worker 数 × N，冷却窗口也会被稀释。
#
# 当前契约（最小且可证伪）：
#   * 单 Worker / 未声明 worker 数：正常启用，coordination 字段如实标注
#     capacity_is_global=False（未声明时是「假定单进程」，不是「保证」）。
#   * 声明 worker 数 > 1 且没有共享协调层：**启动期拒绝**（fail closed）。
#     没有 Redis 之类的共享后端时，多 Worker 下本层无法兑现它宣称的账号保护，
#     静默按每 Worker 上限放行等于把「worker 数 × 上限」的真实并发当成上限。
#     与其降级运行并让人误以为已受保护，不如拒绝启动，把问题交给部署方：
#     要么回到单 Worker，要么先落地共享协调层。
#   * 声明了 worker 数但读不出「一个正整数」（例如 WEB_CONCURRENCY=0 或 auto）：
#     同样算无法证明单进程，同样启动期拒绝。0 不是「一个 worker」——gunicorn
#     把 0 展开成 (2 × CPU 核数) + 1，把它读成未声明就是在多 Worker 下静默放行。
#   * 声明了共享协调层（ANTIBAN_COORDINATOR_URL）：本层**没有**协调层客户端，
#     所以这个声明既不能解锁多 Worker，也不能被静默忽略——启动期拒绝，并在
#     coordination 里如实报告「声明了但不可用」。假装协调层生效才是 fail open。
# 判定与拒绝都放在 antiban 层，因为它才是唯一知道自身协调能力的地方。
# ---------------------------------------------------------------------------
COORDINATION_DISABLED = "disabled"
COORDINATION_SINGLE_PROCESS = "single_process"
COORDINATION_SINGLE_PROCESS_ASSUMED = "single_process_assumed"
COORDINATION_MULTI_PROCESS_UNCOORDINATED = "multi_process_uncoordinated"
COORDINATION_COORDINATOR_UNUSABLE = "coordinator_declared_unusable"

# worker 声明状态。区分「没声明」与「声明了但读不出来」：
#   前者是「假定单进程」（既有形态），后者必须按多 Worker 处理（fail closed）。
WORKERS_ABSENT = "absent"
WORKERS_DECLARED = "declared"
WORKERS_UNUSABLE = "unusable"

# 进程模型由部署方声明。这不是凭据，只是 worker 数量。
_WORKER_ENV_VARS = ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS", "WORKERS")

# 共享协调层的声明入口。只认本层命名空间下的变量：通用的 REDIS_URL 可能属于
# 别的子系统，拿它当「antiban 已协调」的证据会是凭空的跨模块推断。
_COORDINATOR_ENV_VARS = ("ANTIBAN_COORDINATOR_URL", "ANTIBAN_REDIS_URL")


class CoordinationConfigError(RuntimeError):
    """协调能力与部署声明不匹配。启动期抛出即 fail closed。"""


class UncoordinatedMultiWorkerError(CoordinationConfigError):
    """antiban 已启用，但部署形态是多 Worker 且没有共享协调层。

    进程内状态无法在多 Worker 间共享，容量与冷却会被按 worker 数稀释。
    启动期抛此异常即 fail closed：拒绝在无法兑现保护的情况下运行。
    """


class UnusableCoordinatorError(CoordinationConfigError):
    """部署声明了共享协调层，但本层没有可用的协调层客户端。

    声称「已协调」而实际仍按进程内状态运行，正是本层要避免的 fail open。
    启动期抛此异常：要么去掉这个声明，要么先落地能真正使用的协调层。
    """


def _worker_declaration() -> Tuple[str, Optional[int]]:
    """读取部署声明的 worker 数。

    返回 (state, count)：
      (absent, None)   没有任何声明——既有「假定单进程」形态；
      (declared, n)    所有声明都是正整数，取最大值作为上界；
      (unusable, None) 有声明但不是正整数（0 / auto / 4,4 ...）。**不得**当成
                       未声明：0 与 auto 在主流服务器里都是「由框架决定」，
                       而框架的决定通常是多进程。
    """
    counts: List[int] = []
    for var in _WORKER_ENV_VARS:
        raw = os.getenv(var)
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        try:
            value = int(text)
        except (TypeError, ValueError):
            return WORKERS_UNUSABLE, None
        if value < 1:
            return WORKERS_UNUSABLE, None
        counts.append(value)
    if not counts:
        return WORKERS_ABSENT, None
    return WORKERS_DECLARED, max(counts)


def _declared_worker_source() -> Optional[str]:
    """哪个环境变量给出了 worker 声明。只返回变量名，绝不回显其值。"""
    for var in _WORKER_ENV_VARS:
        raw = os.getenv(var)
        if raw is not None and str(raw).strip():
            return var
    return None


def _declared_coordinator() -> Optional[str]:
    """共享协调层的声明（已脱敏）。未声明返回 None。

    返回值是「scheme://…:摘要」形式：协调层 URL 通常内嵌密码，原值一律不入日志、
    不入指标。这里只回答「有没有声明、声明的是哪一类」，不回答「能不能用」——
    能不能用由本层是否真的实现了协调客户端决定。
    """
    for var in _COORDINATOR_ENV_VARS:
        raw = os.getenv(var)
        if raw is None or not str(raw).strip():
            continue
        return redact_proxy(str(raw).strip())
    return None


def _declared_coordinator_source() -> Optional[str]:
    """声明协调层的环境变量名（便于运维定位），不回显其值。"""
    for var in _COORDINATOR_ENV_VARS:
        raw = os.getenv(var)
        if raw is not None and str(raw).strip():
            return var
    return None


def coordination_status() -> Dict[str, Any]:
    """本层协调能力的事实陈述。绝不声称多 Worker 安全。"""
    workers_state, workers = _worker_declaration()
    coordinator = _declared_coordinator()
    if not configs.enable_antiban:
        mode = COORDINATION_DISABLED
    elif coordinator is not None:
        # 有协调层声明但没有可用的协调客户端：既不能算已协调，也不能算未声明
        mode = COORDINATION_COORDINATOR_UNUSABLE
    elif workers_state == WORKERS_UNUSABLE:
        mode = COORDINATION_MULTI_PROCESS_UNCOORDINATED
    elif workers_state == WORKERS_ABSENT:
        mode = COORDINATION_SINGLE_PROCESS_ASSUMED
    elif workers > 1:
        mode = COORDINATION_MULTI_PROCESS_UNCOORDINATED
    else:
        mode = COORDINATION_SINGLE_PROCESS
    return {
        "mode": mode,
        "declared_workers": workers,
        "worker_declaration": workers_state,
        "worker_declaration_source": _declared_worker_source() if configs.enable_antiban else None,
        # 声明 ≠ 可用。没有可用的共享协调客户端时这里永远是 None。
        "declared_shared_coordinator": coordinator,
        "declared_shared_coordinator_source": (
            _declared_coordinator_source() if configs.enable_antiban else None
        ),
        # 没有共享协调层，容量永远是本进程口径
        "capacity_is_global": False,
        "shared_coordinator": None,
        "state_scope": "process",
    }


def _log_coordination_status(status: Dict[str, Any]) -> None:
    if status["mode"] == COORDINATION_DISABLED:
        return
    if status["mode"] == COORDINATION_COORDINATOR_UNUSABLE:
        logger.error(
            f"[antiban] coordination={COORDINATION_COORDINATOR_UNUSABLE} "
            f"declared_by={status['declared_shared_coordinator_source']}: this build has no "
            f"coordinator client, so shared capacity is not in effect."
        )
        return
    if status["mode"] == COORDINATION_MULTI_PROCESS_UNCOORDINATED:
        logger.error(
            f"[antiban] coordination={COORDINATION_MULTI_PROCESS_UNCOORDINATED} "
            f"workers={status['declared_workers']} "
            f"declaration={status['worker_declaration']} "
            f"declared_by={status['worker_declaration_source']}: per-account concurrency, "
            f"cooldown and circuit state are process-local; effective per-account "
            f"concurrency is workers x cap and cooldowns are diluted. No shared "
            f"coordinator configured."
        )
        return
    logger.info(f"[antiban] coordination={status['mode']} capacity_scope=process")


def _refuse_uncoordinated_multi_worker(status: Dict[str, Any]) -> None:
    """声明多 Worker（或声明不可用）且无共享协调层 → 启动期拒绝（fail closed）。

    先记 ERROR 再抛：日志留下「为什么拒绝了」，异常让进程起不来，
    两条证据都需要，缺一条就会变成「静默降级」。
    """
    if status["mode"] != COORDINATION_MULTI_PROCESS_UNCOORDINATED:
        return
    _log_coordination_status(status)
    source = status["worker_declaration_source"] or "/".join(_WORKER_ENV_VARS)
    if status["worker_declaration"] == WORKERS_UNUSABLE:
        declared = (
            f"{source} is set but does not read as a positive worker count (0 and "
            f"framework keywords such as 'auto' mean 'let the server decide', which is "
            f"usually several processes)"
        )
    else:
        declared = f"{status['declared_workers']} workers are declared"
    raise UncoordinatedMultiWorkerError(
        f"antiban is enabled but {declared} and no "
        f"shared coordinator is configured. Per-account concurrency, cooldown and circuit "
        f"state are process-local, so effective per-account concurrency would be "
        f"workers x cap and cooldowns would be diluted. Refusing to start: run a single "
        f"worker, or deploy a shared coordinator before enabling ENABLE_ANTIBAN. "
        f"(Worker count is read from {'/'.join(_WORKER_ENV_VARS)}; a platform-injected "
        f"value you do not control can be unset or pinned to 1.)"
    )


def _refuse_unusable_coordinator(status: Dict[str, Any]) -> None:
    """声明了共享协调层但本层用不上 → 启动期拒绝（fail closed）。

    静默忽略这个声明的后果是：运维以为每号上限是全局的，实际仍是每进程一份。
    这里选择起不来，并把「该去掉哪个变量 / 该先落地什么」写进异常。
    """
    if status["mode"] != COORDINATION_COORDINATOR_UNUSABLE:
        return
    _log_coordination_status(status)
    raise UnusableCoordinatorError(
        f"antiban is enabled and "
        f"{status['declared_shared_coordinator_source']} declares a shared coordinator, but "
        f"this build has no coordinator client: per-account concurrency, cooldown and circuit "
        f"state would still be process-local, so shared capacity would NOT be in effect. "
        f"Refusing to start rather than run with a false claim of coordination. Unset "
        f"{status['declared_shared_coordinator_source']} to run with process-local state, or "
        f"deploy a build that implements the coordinator client."
    )


def redact_proxy(proxy_url: Optional[str]) -> str:
    """代理 URL 的可记录形式：保留 scheme，其余（含 user:pass@host:port）不可逆摘要。

    代理串常内嵌账号密码，整条都是凭据。日志只需要「是哪一个出口」这一区分度，
    摘要即可满足；原值一律不落日志。
    """
    if not proxy_url:
        return "proxy:none"
    scheme, sep, rest = str(proxy_url).partition("://")
    if not sep:
        scheme, rest = "", proxy_url
    digest = hashlib.sha256(str(proxy_url).encode("utf-8")).hexdigest()[:12]
    return f"{scheme}://proxy:{digest}" if scheme else f"proxy:{digest}"


def redacted_error_label(exc: Exception) -> str:
    """异常的可记录标签——只保留类型，以及 ``HTTPException`` 的状态码。

    丢弃 message 与 detail，因为这条路径上两者都可能是凭据：

      * message 由第三方库拼装。``utils/Client`` 基于 curl，代理串写错时 curl 会把
        整条 ``http://user:pass@host:port`` 回显进 ``ProxyError``（本机实测：
        ``Unsupported proxy syntax in 'http://proxy-user-...:...@127.0.0.1:99999'``）。
      * ``detail`` 在上游调用路径上是**上游响应体**（``raise HTTPException(detail=r.text)``）。

    需要保留 ``detail`` 的路径请用 ``gateway.backend.safe_exception_label``：那里的
    detail 是本地字面量词表（"Failed to solve proof of work"），保留它才能区分
    失败发生在哪一步。判断标准只有一条——**detail 是本地造的还是别人给的**。
    """
    if isinstance(exc, HTTPException):
        return f"HTTPException status={exc.status_code}"
    return type(exc).__name__


@dataclass
class AntibanContext:
    token: str = ""
    bucket_id: Optional[str] = None
    proxy_url: Optional[str] = None
    header_overrides: Dict[str, str] = field(default_factory=dict)
    tz_offset_min: Optional[int] = None
    fp_overrides: Dict[str, Any] = field(default_factory=dict)
    enabled: bool = False
    feature: str = "chat"
    concurrency_acquired: bool = False
    # 准入结论。被拒时 concurrency_acquired 必为 False，
    # 既有 ChatService 的 503 分支因此继续生效（向后兼容）。
    admission_denied: bool = False
    denial_reason: str = ""
    denial_status: int = 0
    # 分类信号（见 DenialClass）。denial_status 是既有契约，这两个字段是新增的。
    denial_category: str = ""
    retry_after_s: int = 0
    # HALF_OPEN 探针占用：本次请求是不是那个唯一探针（§4.3 / §8 不变量 4）。
    # 与槽位同理记在请求上下文里——「哪次请求占了探针」只有调用方知道。
    probe_claimed: bool = False
    _probe_owner: Optional[object] = field(default=None, repr=False)
    _lease: Optional[concurrency.Lease] = None
    _feature_probe: Optional[object] = field(default=None, repr=False)


def denial_class(reason: str) -> DenialClass:
    """把拒绝原因解析为有界表项。表外原因归一到 unclassified。

    归一的同时不吞掉诊断信息：原值仍会写进日志，运维查得到「代码里有个没登记
    的原因」；但计数与对外字段只使用有界枚举，指标标签空间不会被任意字符串撑开。
    """
    return DENIAL_CLASSES.get(reason, UNCLASSIFIED_DENIAL)


def denial_detail(reason: str, retry_after_s: int = 0) -> Dict[str, Any]:
    """拒绝原因的结构化 detail：调用方据此区分「属于哪一类」，不需要解析文本。"""
    entry = denial_class(reason)
    payload: Dict[str, Any] = {
        "error": DENIAL_ERROR_CODE,
        "reason": entry.reason,
        "category": entry.category,
        "retry_same_account": entry.retry_same_account,
    }
    if retry_after_s and retry_after_s > 0:
        payload["retry_after_s"] = int(retry_after_s)
    return payload


def denial_headers(reason: str, retry_after_s: int = 0) -> Dict[str, str]:
    """与 detail 同源的响应头，供不解析响应体的调用方读取分类。"""
    entry = denial_class(reason)
    headers = {
        HEADER_DENIAL_CATEGORY: entry.category,
        HEADER_DENIAL_REASON: entry.reason,
    }
    if retry_after_s and retry_after_s > 0:
        headers[HEADER_RETRY_AFTER] = str(int(retry_after_s))
    return headers


def known_denial_classes() -> List[Dict[str, Any]]:
    """拒绝原因 → 对外表达的有界表。

    与 circuit.known_error_classes 同一理由：哪类拒绝映射到什么状态码、什么类别，
    不能只存在于代码里，否则运维只能靠读源码反推面板上的数字。
    """
    return [
        {
            "reason": c.reason,
            "category": c.category,
            "status": c.status,
            "retry_same_account": c.retry_same_account,
        }
        for c in _DENIAL_CLASSES
    ]


def _cooldown_retry_after(token: str) -> int:
    """距该账号冷却到期的秒数（向上取整）。0 表示已到期或未知。

    只暴露「还要等多久」这一个数值——它是调用方退避所需的信息，不含任何凭据。
    """
    remaining = cooldown.get_next_available(token) - time.time()
    return int(math.ceil(remaining)) if remaining > 0 else 0


def _count_denial(entry: DenialClass) -> None:
    """匿名计数：按有界原因/类别，并记录该类别的首次与最近一次被拒时间。

    时间戳是「静默变黑」的关键：只有计数时，一个已经冻结的计数器和一个没有流量
    的计数器在面板上是同一个画面；first_seen/last_seen 让「从什么时候开始」可查，
    这正是「三个账号静默失效数日」当时看不见的那一半证据。
    """
    global _admission_denied_total

    now = time.time()
    _admission_denials[entry.reason] = _admission_denials.get(entry.reason, 0) + 1
    _admission_denials_by_category[entry.category] = (
        _admission_denials_by_category.get(entry.category, 0) + 1
    )
    _admission_first_seen.setdefault(entry.category, now)
    _admission_last_seen[entry.category] = now
    _admission_denied_total += 1


def _release_probe(ctx: Optional[AntibanContext]) -> None:
    """归还本请求在熔断门控处认领的 HALF_OPEN 探针（幂等）。

    认领是**按请求**的占用：只有持有 ctx 的调用方知道这次请求是不是那个唯一探针。
    归还同样从 ctx 出发——按 token 猜会放掉别人的探针，等于让第二个探针溜进来。
    """
    if ctx is None or not ctx.probe_claimed:
        return
    ctx.probe_claimed = False
    circuit.release_probe(ctx.token, ctx._probe_owner)
    ctx._probe_owner = None


def _deny(ctx: AntibanContext, reason: str, retry_after_s: int = 0) -> AntibanContext:
    """标记准入拒绝并计入匿名统计。调用点必须保证此刻未持有槽位。

    探针占用在这里一并归还：门控处认领的探针可能到冷却 / 并发 / 复查这些后继步骤
    才被拒。认领不归还的后果不是少一个探针，而是**这个号再也发不出探针**——状态机
    停在 HALF_OPEN，每个新请求都被上一次的认领挡住。这是测试覆盖不到的路径，
    所以放在唯一的拒绝漏斗里，而不是逐个调用点补。
    """
    entry = denial_class(reason)
    ctx.admission_denied = True
    ctx.denial_reason = entry.reason
    ctx.denial_category = entry.category
    ctx.denial_status = entry.status
    ctx.retry_after_s = int(retry_after_s) if retry_after_s and retry_after_s > 0 else 0
    ctx.concurrency_acquired = False
    protection.release_probe(ctx.token, ctx.feature, ctx._feature_probe)
    ctx._feature_probe = None
    _release_probe(ctx)
    _count_denial(entry)
    # 只记录匿名标识与原因；token 前缀不算脱敏，绝不入日志。
    # 表外原因在这里仍然按原值打印，收敛的是计数键，不是诊断能力。
    logger.warning(
        f"[antiban] admission denied: {reason} [{entry.category}] -> {entry.status} "
        f"({concurrency.anon_id(ctx.token)})"
    )
    return ctx


def _ineligible_reason(ctx: AntibanContext) -> Optional[str]:
    """账号/桶此刻是否仍有资格。等待前后都要跑一遍。

    冷却 sleep 与并发排队期间号可能被判死、桶可能被降级；只在等待前检查一次
    等于让「等待窗口里新变坏的号」畅通无阻。
    """
    if ctx.token and circuit.is_token_dead(ctx.token):
        return "account_dead"
    if not circuit.is_bucket_allowed(ctx.bucket_id):
        # 判定 fail closed，标签区分 dead（出口已不存在）与 degraded（可重试）
        return circuit.bucket_denial_reason(ctx.bucket_id)
    return None


def admission_error(ctx: Optional[AntibanContext]) -> Optional[HTTPException]:
    """把准入拒绝翻译成调用方可直接抛出的 HTTPException；放行则返回 None。

    对外同时给出三条同源信息，调用方按自己的能力任选：
      * status_code（既有契约，本次改动未改变任何一个值）；
      * detail（结构化 JSON：error / reason / category / retry_same_account）；
      * 响应头 X-Antiban-Denial-Category / -Reason（可选 Retry-After）。

    三者都来自 DENIAL_CLASSES 这一张表，不会互相矛盾；表里没有的原因归一为
    unclassified，但状态码仍是 503——分类不能把「失败」变成「不是失败」。
    """
    if not ctx or not ctx.admission_denied:
        return None
    return HTTPException(
        status_code=ctx.denial_status,
        detail=denial_detail(ctx.denial_reason, ctx.retry_after_s),
        headers=denial_headers(ctx.denial_reason, ctx.retry_after_s),
    )


def get_admission_stats() -> Dict[str, int]:
    """按拒绝原因的累计计数（匿名，不含任何账号标识）。"""
    return dict(_admission_denials)


def get_admission_observability(active: bool = True) -> Dict[str, Any]:
    """准入观测快照：分母、按原因/类别的计数与占比、各类别的首次与最近一次被拒。

    「一整个档位的号静默变黑」在这里有确定形状：某个 category 的计数从 0 开始
    单调上升，rate_by_category 给出它占准入尝试的比例，category_first_seen 给出
    它开始变黑的时间。只有计数、没有分母与时间时，一个已经冻结的计数器和一个
    没有流量的计数器在面板上是同一个画面——那正是当时看不见事故的原因。

    by_reason / by_category / rate_* 对**全部**已知枚举零填充：序列从 0 变 N
    与序列从「不存在」变 N 在图形上是两种不同的东西，前者才能告警。
    category_first_seen / category_last_seen 保持稀疏（没见过就没有时间）。

    active=False（antiban 关闭）时返回同形状的零值：键集合在开关两侧一致，
    消费方不需要两套解析。
    """
    attempts = _admission_attempts if active else 0
    denied = _admission_denied_total if active else 0

    def _rate(count: int) -> float:
        return round(count / attempts, 4) if attempts else 0.0

    by_reason = {r: 0 for r in BOUNDED_DENIAL_REASONS}
    if active:
        for reason, count in _admission_denials.items():
            by_reason[reason] = count
    by_category = {c: 0 for c in DENIAL_CATEGORIES}
    if active:
        for category, count in _admission_denials_by_category.items():
            by_category[category] = count

    return {
        "attempts": attempts,
        "denied": denied,
        "denial_rate": _rate(denied),
        "by_reason": by_reason,
        "by_category": by_category,
        "rate_by_reason": {r: _rate(n) for r, n in by_reason.items()},
        "rate_by_category": {c: _rate(n) for c, n in by_category.items()},
        "category_first_seen": dict(_admission_first_seen) if active else {},
        "category_last_seen": dict(_admission_last_seen) if active else {},
    }


def reset_admission_stats() -> None:
    global _admission_attempts, _admission_denied_total

    _admission_denials.clear()
    _admission_denials_by_category.clear()
    _admission_first_seen.clear()
    _admission_last_seen.clear()
    _admission_attempts = 0
    _admission_denied_total = 0


# ---------------------------------------------------------------------------
# 席位分配拒绝 → 匿名比率（`denial_rate_by_reason`）
#
# 上面那张表管的是**准入层**（这个号此刻能不能发请求）；本表管的是**席位层**
# （这个 Seed 此刻能不能拿到一个账号）。它们共用同一套机制，但是两张有界表：
#
#   * 上表每一项都带一个 HTTP 状态码，因为准入拒绝就是对外响应（403 换号 /
#     503 重试）。席位拒绝不是响应——它经 ``gateway/saas.py::_ALLOCATION_MESSAGES``
#     变成一句用户可读文案。给席位原因编一个状态码，等于把不存在的契约写进面板。
#   * 上表的零填充是「准入」的分母。把席位原因并进去，面板会在准入拒绝下面显示
#     一排恒为 0 的席位原因，读起来像「准入层可能这样拒绝」。
#
# 共用的部分才是关键的那部分：同一个 frozen dataclass 形状、同一套「有界枚举 +
# 零填充 + 未登记归一 + 首次/最近时间线」纪律。词表各自有界，机制只有一套。
# 拒绝码本身由 ``utils.seed_lifecycle`` 生产，两边不会各记一份。
#
# 这张表存在的理由只有一条：**「该释放没释放」必须能被观测到。**
# ``no_healthy_candidate`` 单独升高说明号池真的没容量；它和 ``exclusive_conflict``
# **同时**升高，才是释放环节漏了的指纹——单独看任何一个都分不出这两件事，
# 因为「没容量」和「有容量但被挂着」在只有总数的时候是同一个数字。
#
# 与 ``DENIAL_CLASSES`` 一样，计数键必须是有界枚举：面板标签不能由任意字符串
# 填充。表外原因归一到 ``unclassified``，但原值仍进日志。
# ---------------------------------------------------------------------------

CATEGORY_SEAT_UNAVAILABLE = "seat_unavailable"    # 该档此刻没有可用账号
CATEGORY_SEAT_CONTENDED = "seat_contended"        # 账号在别人手里（等释放 / 加号）
CATEGORY_NOT_ENTITLED = "not_entitled"            # 调用方自己没有有效权益
CATEGORY_MISCONFIGURED = "misconfigured"          # 容量/参数没配好，重试无用
CATEGORY_STORE_FAILURE = "store_failure"          # 数据层故障，重试可能成功


@dataclass(frozen=True)
class SeatDenialClass:
    """一个席位分配拒绝原因的对外表达。

    category           有界类别，供面板粗粒度分档。
    retry_same_seed    同一个 Seed 稍后重试是否可能成功。它是**新增信息**，不是
                       对任何既有语义的重新解释：``exclusive_conflict`` 与
                       ``capacity_exceeded`` 都可能靠时间解决（别人到期），
                       ``auth_not_active`` 不会（要运营者动作）。
    """

    reason: str
    category: str
    retry_same_seed: bool


_SEAT_DENIAL_CLASSES: Tuple[SeatDenialClass, ...] = (
    # 号池里没有可用候选：加号、换档，或等健康检查把号判回来。
    SeatDenialClass("no_healthy_candidate", CATEGORY_SEAT_UNAVAILABLE, True),
    SeatDenialClass("account_unknown", CATEGORY_SEAT_UNAVAILABLE, True),
    SeatDenialClass("account_not_healthy", CATEGORY_SEAT_UNAVAILABLE, True),
    SeatDenialClass("memory_policy_unverified", CATEGORY_SEAT_UNAVAILABLE, True),
    SeatDenialClass("cross_tier", CATEGORY_SEAT_UNAVAILABLE, True),
    # 账号在别人手里。共享是「名额满」，独享是「不是独占的」——两者对用户的
    # 动作不同（重试 vs 等/加号），所以分开计数，不合并成一个「忙」。
    SeatDenialClass("capacity_exceeded", CATEGORY_SEAT_CONTENDED, True),
    SeatDenialClass("exclusive_conflict", CATEGORY_SEAT_CONTENDED, True),
    # 调用方自己没有权益。这是**分配前**的拒绝，不是容量问题。
    SeatDenialClass("no_entitlement", CATEGORY_NOT_ENTITLED, True),
    SeatDenialClass("auth_not_active", CATEGORY_NOT_ENTITLED, False),
    SeatDenialClass("operator_seed", CATEGORY_NOT_ENTITLED, False),
    # 配置问题：重试改不了任何东西，要运营者动配置。
    SeatDenialClass("capacity_unconfigured", CATEGORY_MISCONFIGURED, False),
    SeatDenialClass("invalid_args", CATEGORY_MISCONFIGURED, False),
    # 数据层。它既不是「没容量」也不是「没权益」，混进任何一类都会误导排查方向。
    SeatDenialClass("store_error", CATEGORY_STORE_FAILURE, True),
)

SEAT_DENIAL_CLASSES: Dict[str, SeatDenialClass] = {c.reason: c for c in _SEAT_DENIAL_CLASSES}

# 未登记的席位拒绝原因归一到这一项。retry_same_seed=True 与准入层同理由：分类
# 信息不得让一次未知拒绝看起来比一次可重试拒绝更绝望。
UNCLASSIFIED_SEAT_DENIAL = SeatDenialClass(
    UNCLASSIFIED_DENIAL.reason, CATEGORY_UNCLASSIFIED, True
)

BOUNDED_SEAT_DENIAL_REASONS: Tuple[str, ...] = tuple(
    c.reason for c in _SEAT_DENIAL_CLASSES
) + (UNCLASSIFIED_SEAT_DENIAL.reason,)

SEAT_DENIAL_CATEGORIES: Tuple[str, ...] = tuple(
    dict.fromkeys(c.category for c in _SEAT_DENIAL_CLASSES)
) + (CATEGORY_UNCLASSIFIED,)

# 匿名计数：只有原因/类别、分母与时间。无账号、无 Seed、无邮箱。
_seat_attempts = 0
_seat_denied_total = 0
_seat_denials: Dict[str, int] = {}
_seat_denials_by_category: Dict[str, int] = {}
_seat_first_seen: Dict[str, float] = {}
_seat_last_seen: Dict[str, float] = {}


def seat_denial_class(reason: str) -> SeatDenialClass:
    """席位拒绝原因 → 有界表项；表外原因归一到 unclassified。"""
    return SEAT_DENIAL_CLASSES.get(reason, UNCLASSIFIED_SEAT_DENIAL)


def known_seat_denial_classes() -> List[Dict[str, Any]]:
    """席位拒绝原因 → 类别 / 是否可同 Seed 重试。与拒绝码生产方同源。"""
    return [
        {
            "reason": c.reason,
            "category": c.category,
            "retry_same_seed": c.retry_same_seed,
        }
        for c in _SEAT_DENIAL_CLASSES
    ]


def record_seat_attempt() -> None:
    """一次席位分配尝试。分母不属于任何原因，因此单独记。

    没有分母的计数读不出「拒绝比率」——一个总数 12 在 12 次尝试和 12000 次尝试
    下是完全不同的两件事。
    """
    global _seat_attempts

    _seat_attempts += 1


def record_seat_denial(reason: str) -> None:
    """一次席位分配拒绝。未知原因归一后计数，原值由调用方写进日志。"""
    global _seat_denied_total

    entry = seat_denial_class(reason)
    now = time.time()
    _seat_denials[entry.reason] = _seat_denials.get(entry.reason, 0) + 1
    _seat_denials_by_category[entry.category] = (
        _seat_denials_by_category.get(entry.category, 0) + 1
    )
    _seat_first_seen.setdefault(entry.category, now)
    _seat_last_seen[entry.category] = now
    _seat_denied_total += 1


def get_seat_denial_observability() -> Dict[str, Any]:
    """席位分配观测快照：分母 + 按原因/类别的计数与**拒绝比率** + 时间线。

    ``denial_rate_by_reason`` 是本模块给面板的那一个数：某个原因占全部分配尝试
    的比例。它与 ``by_reason``（计数）必须同时给：比率能横向比「谁在涨」，
    计数才能看出「量级是不是值得管」。

    零填充覆盖全部有界枚举，理由与准入层相同：序列从 0 变 N 才可告警，
    「键不存在」和「一直是 0」在图形上不是一回事。

    与 antiban 开关**无关**：席位分配不依赖 antiban，快照形状不应随它变化。
    """
    attempts = _seat_attempts
    denied = _seat_denied_total

    def _rate(count: int) -> float:
        return round(count / attempts, 4) if attempts else 0.0

    by_reason = {r: 0 for r in BOUNDED_SEAT_DENIAL_REASONS}
    for reason, count in _seat_denials.items():
        by_reason[reason] = count
    by_category = {c: 0 for c in SEAT_DENIAL_CATEGORIES}
    for category, count in _seat_denials_by_category.items():
        by_category[category] = count

    return {
        "attempts": attempts,
        "denied": denied,
        "denial_rate": _rate(denied),
        "by_reason": by_reason,
        "by_category": by_category,
        "denial_rate_by_reason": {r: _rate(n) for r, n in by_reason.items()},
        "denial_rate_by_category": {c: _rate(n) for c, n in by_category.items()},
        "reason_first_seen": dict(_seat_first_seen),
        "reason_last_seen": dict(_seat_last_seen),
        "known_denial_classes": known_seat_denial_classes(),
    }


def reset_seat_denial_stats() -> None:
    global _seat_attempts, _seat_denied_total

    _seat_denials.clear()
    _seat_denials_by_category.clear()
    _seat_first_seen.clear()
    _seat_last_seen.clear()
    _seat_attempts = 0
    _seat_denied_total = 0


async def init() -> None:
    """应用启动时调用。"""
    if not configs.enable_antiban:
        logger.info("[antiban] disabled; original behavior preserved")
        return

    # 先把部署形态说清楚：多 Worker 无协调层必须启动即拒绝，不能静默按本进程上限放行；
    # 声明了协调层但本层用不上，同样是「假装已协调」，也必须拒绝启动。
    status = coordination_status()
    _refuse_unusable_coordinator(status)
    _refuse_uncoordinated_multi_worker(status)
    _log_coordination_status(status)

    # 冷启动：把已加载 tokens 批量分配到桶（已绑定则跳过）
    try:
        import utils.globals as _globals  # 避免循环
        bucket.bulk_assign(list(_globals.token_list))
    except Exception as e:
        logger.error(f"[antiban] bulk_assign on startup failed: {e}")

    stats = bucket.get_bucket_stats()
    logger.info(
        f"[antiban] enabled | buckets={stats['bucket_count']} "
        f"accounts={stats['account_total']} healthy={stats['healthy']} degraded={stats.get('degraded', 0)}"
    )

    # D4: 后台异步探测 oai-client-version 是否过旧（不阻塞启动）
    try:
        import asyncio
        from utils.antiban import version_check
        asyncio.create_task(version_check.probe_and_compare())
    except Exception as e:
        logger.info(f"[antiban] version_check schedule failed: {e}")


def _circuit_gate(ctx: AntibanContext) -> Optional[AntibanContext]:
    """§4.3 的账号熔断门控：占用任何资源**之前**判定，被拒则返回已标记的 ctx。

    三态语义在准入层的落点（状态机建在 `circuit`，闸门装在这里）：

      OPEN                  → deny(cooldown, retry_after=next_available - now)，§8 不变量 3
      HALF_OPEN 已有探针    → deny(bucket_degraded)，§8 不变量 4
      HALF_OPEN 且无探针    → 放行，并**在本请求 ctx 上**记下探针占用
      CLOSED / 未知 token   → 放行

    先结算再判定：OPEN → HALF_OPEN 的前提是「退避已过期」，而准入是这条边的驱动者
    之一（§4.1）。少了这一句，一个到期的 OPEN 账号会被永久拒绝——退避已经归零，
    却仍然发不出那个唯一能证明它恢复的探针。

    Settlement also waits for outstanding leases; the claim identifies this
    request across state transitions and asynchronous waits.
    """
    if not ctx.token:
        return None
    circuit.maybe_open_halfopen(ctx.token)
    reason, retry_after_s, claimed = circuit.admission_gate(ctx.token)
    if claimed is not None:
        ctx.probe_claimed = True
        ctx._probe_owner = claimed
    if reason:
        return _deny(ctx, reason, retry_after_s=retry_after_s)
    return None


async def acquire_context(req_token: Optional[str], *, feature: str = "chat", priority: int = 0) -> AntibanContext:
    """在 ChatService.initialize_request_context() 中调用。

    准入顺序（先便宜的判断，再占资源）：
      1. 死号 → 403，不占槽位，也不产生任何桶绑定；
      2. 桶降级/失效 → 503，不占槽位；
      3. 严格绑定下分不到健康桶 → 503，不占槽位；
      4. 账号熔断（§4.3）：OPEN → 503 cooldown；HALF_OPEN 已有探针在飞 →
         503 bucket_degraded；HALF_OPEN 且无探针 → 本请求即那个唯一探针；
      5. 冷却未到期且等不起 → 503，不占槽位；
      6. 并发打满 → 503，不占槽位；
      7. 拿到槽位后复查 1、2、4：等待窗口里新变坏的号必须在此被挡住，
         槽位与探针占用一并归还；
      8. 放行，其后任何失败/取消都把槽位还回去。

    被拒时返回的 ctx 带 admission_denied / denial_status / denial_category，且
    concurrency_acquired=False、探针占用已归还。
    """
    global _admission_attempts

    ctx = AntibanContext(token=req_token or "", enabled=configs.enable_antiban, feature=feature)
    if not configs.enable_antiban:
        return ctx

    # 计数分母：只有知道「一共来了多少次准入」，「被拒 N 次」才是可读的比率。
    # 纯计数，不改变任何判定。
    _admission_attempts += 1

    # 1. 死号：最便宜、也最确定的判断，且必须在分配之前——给一个已封的号建绑定
    #    （写 routing_config / 桶索引）是无谓的副作用，还会让它挤占健康桶的位置。
    if ctx.token and circuit.is_token_dead(ctx.token):
        return _deny(ctx, "account_dead")

    remaining = protection.remaining(ctx.token, feature)
    if remaining:
        return _deny(ctx, "cooldown", retry_after_s=remaining)

    # 已绑定即复用；未绑定在此分配
    ctx.bucket_id = bucket.assign_account(ctx.token)
    from utils.routing import expand_bound_proxy
    ctx.proxy_url = expand_bound_proxy(ctx.token, bucket.get_bucket_proxy(ctx.token))

    # 2. 桶降级/失效：等待之前先挡掉，省下排队成本。
    #    必须排在「分不到桶」之前：桶降级是确定的结论，而分不到桶最多只是 503 语义。
    reason = _ineligible_reason(ctx)
    if reason:
        return _deny(ctx, reason)

    # 3. 严格绑定：分不到桶的号没有任何出口保证。bucket.assign_account 返回 None 的
    #    语义正是「这个号此刻绑不到任何健康出口」，而严格模式承诺每个号有固定出口。
    #    把 None 当成「无需绑定」放过去，等于让请求走一个没有绑定保证的出口。
    #    边界：配方里一个桶都没有时（未配代理）不存在可违约的绑定，继续放行——
    #    那是「没启用出口固定」，不是「固定失败」。宽松模式同理是显式选择。
    if ctx.bucket_id is None and configs.strict_ip_binding and bucket.has_buckets():
        return _deny(ctx, "no_healthy_bucket")

    # 4. 账号熔断门控（§4.3）。必须排在并发之前：每号上限 N > 1 时第二个请求照样
    #    拿得到槽位，靠「槽位恰好用完」是挡不住第二个探针的——挡它的是探针门控本身。
    #    也必须排在冷却之前：HALF_OPEN 的准入前提与冷却窗口无关（退避已经过期），
    #    而冷却判定若先跑，探针会先被认领、再被冷却步骤拒掉（认领归还在 `_deny` 里）。
    gate_denial = _circuit_gate(ctx)
    if gate_denial is not None:
        return gate_denial

    deadline = time.monotonic() + configs.account_concurrency_wait_seconds
    # The probe is already reserved: cancellation during either wait must release it.
    try:
        if not await cooldown.wait_or_skip(ctx.token, max_wait=max(0, deadline - time.monotonic())):
            return _deny(ctx, "cooldown", retry_after_s=_cooldown_retry_after(ctx.token))
        wait, ctx._feature_probe = protection.claim_probe(ctx.token, feature)
        if wait:
            return _deny(ctx, "cooldown", retry_after_s=wait)
        # Observation only: account concurrency never queues or rejects Chat.
        lease = await concurrency.acquire_lease(ctx.token)
        ctx._lease = lease
        ctx.concurrency_acquired = True
    except BaseException:
        release_context(ctx)
        raise

    # 槽位已在手：此后任何异常或取消都必须归还，否则容量单调泄漏
    try:
        # 7. 复查资格。cooldown sleep 与并发排队都是可观测的等待窗口，
        #    号可能在窗口内被判死、桶可能被降级；只查等待前那一次等于放行。
        reason = _ineligible_reason(ctx)
        if reason:
            release_context(ctx)
            return _deny(ctx, reason)

        remaining = protection.remaining(ctx.token, feature)
        if remaining:
            release_context(ctx)
            return _deny(ctx, "cooldown", retry_after_s=remaining)

        # A request queued while CLOSED must not join a later HALF_OPEN probe.
        state = circuit.circuit_state(ctx.token)
        if state is circuit.CircuitState.OPEN:
            release_context(ctx)
            return _deny(ctx, "cooldown", retry_after_s=_cooldown_retry_after(ctx.token))
        if state is circuit.CircuitState.HALF_OPEN and not circuit.owns_probe(ctx.token, ctx._probe_owner):
            release_context(ctx)
            return _deny(ctx, "bucket_degraded")

        # An already-running request may have received a rate limit while we
        # queued for capacity. Do not start fresh work under its new cooldown,
        # and do not occupy a slot while waiting for another cooldown window.
        if cooldown.get_next_available(ctx.token) > time.time():
            release_context(ctx)
            return _deny(ctx, "cooldown", retry_after_s=_cooldown_retry_after(ctx.token))

        # 地域头（若未查到则保持默认）
        geo_info = geo.get_geo(ctx.proxy_url)
        if geo_info:
            ctx.header_overrides = {
                "accept-language": geo_info.get("accept_language", ""),
                "oai-language": geo_info.get("oai_language", ""),
                "_timezone_name": geo_info.get("timezone", ""),  # 非 header，仅透传给 chat_request
            }
            ctx.tz_offset_min = geo_info.get("tz_offset_min")

        # 指纹扩展（PR-5：按 token 维度补齐 screen/cores/device_memory，并返回拷贝）
        fp = fingerprint.ensure_extended(ctx.token)
        if fp:
            ctx.fp_overrides = fp
    except BaseException:
        release_context(ctx)
        raise

    return ctx


async def report_error(ctx: AntibanContext, status_code: int, detail: Any = None,
                       headers: Any = None) -> None:
    """上报一次错误响应。

    headers 是上游响应头，透传给 circuit 的 429 归因：`Retry-After` 决定退避的
    下界（§8 不变量 1）。传 None 时按「上游没给时间」处理，退回梯度值——这是安全
    的默认，代价只是没有提前预知上游要我们等多久。
    """
    if not ctx.enabled:
        return
    if circuit.circuit_state(ctx.token) is circuit.CircuitState.HALF_OPEN and not circuit.owns_probe(ctx.token, ctx._probe_owner):
        return
    if not protection.report(ctx.token, ctx.feature, status_code, detail, headers):
        circuit.handle_response_error(ctx.token, ctx.bucket_id, status_code, detail, headers)


async def report_network_error(ctx: AntibanContext, error_kind: str = "") -> None:
    """M3: transport 层失败（ConnectionError/超时/DNS）→ 累计后降级桶。"""
    if not ctx.enabled:
        return
    if circuit.circuit_state(ctx.token) is circuit.CircuitState.HALF_OPEN and not circuit.owns_probe(ctx.token, ctx._probe_owner):
        return
    circuit.handle_network_error(ctx.token, ctx.bucket_id, error_kind)


async def report_success(ctx: AntibanContext) -> None:
    if not ctx.enabled:
        return
    protection.success(ctx.token, ctx.feature, ctx._feature_probe)
    cooldown.record_request(ctx.token)
    if (circuit.circuit_state(ctx.token) is not circuit.CircuitState.HALF_OPEN
            or circuit.owns_probe(ctx.token, ctx._probe_owner)):
        circuit.handle_response_success(ctx.token)
    # §4.4 的 200 分支有两个动作：节奏前移（上一行）与熔断器结算（这一行）。
    # 结算这一步不能省：HALF_OPEN 的探针 2xx 只是「观察到恢复」，转 CLOSED 还要
    # 等满 min_dwell_s——那次落地必须有驱动者，响应路径自己就是最自然的那个。
    circuit.maybe_open_halfopen(ctx.token)
    circuit.reset_network_errors(ctx.bucket_id)
    bucket.mark_used(ctx.token)


def sniff_account_warning(ctx: AntibanContext, message: dict, raw_chunk: dict = None) -> None:
    """流式响应中的账号风险嗅探（Step A：仅记录，不联动 cooldown/dead）。

    调用方：chatgpt/chatFormat.py 的 stream_response，在 system 角色 continue 之前。
    设计为同步非阻塞，任何异常都吞掉，确保不影响主流程。
    """
    if not ctx or not ctx.enabled:
        return
    account_risk.sniff(ctx.token, message or {}, raw_chunk or {})


def release_context(ctx: AntibanContext) -> None:
    """释放本请求持有的并发槽位（由 ChatService.close_client 调用）。

    幂等且按租约归属：重复调用是 no-op，不会放掉别的在飞请求的槽位。

    探针占用与槽位同生命周期：请求结束（成功、失败、取消）都归还。探针失败已经把
    状态推回 OPEN 时占用在转移时就清掉了，`circuit.release_probe` 是幂等的。
    """
    if not ctx or not ctx.enabled:
        return
    protection.release_probe(ctx.token, ctx.feature, ctx._feature_probe)
    ctx._feature_probe = None
    concurrency.release_lease(ctx._lease)
    ctx._lease = None
    ctx.concurrency_acquired = False
    _release_probe(ctx)
