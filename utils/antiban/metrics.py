"""算法层指标的只读快照（``INTERFACE_DESIGN.md`` §7 / §4.4）。

这一层不产生新计数，只把三个模块里已有的匿名计数**收拢成有界形状**，供管理端
三块看板（熔断分布 / 请求分析 / 429 归因）与用户侧投影读取：

    拒绝原因计数       ← ``utils.antiban.guard``（准入层，含分母与比率）
    席位拒绝计数       ← ``utils.antiban.guard``（席位分配层，同一套纪律）
    冷却延长原因计数   ← ``utils.antiban.cooldown``
    熔断态分布 / 事件  ← ``utils.antiban.circuit``
    429 归因计数       ← ``circuit``（``scope ∈ {account, node}``）
    探针结果计数       ← ``circuit``（``result ∈ {success, fail}``）
    Retry-After 来源   ← ``circuit``（``winner ∈ {upstream, gradient}``）
    节点降级事件       ← ``circuit``（reason 枚举）
    上游错误分类       ← ``circuit``（``reason:status``）

三条硬约束，与其余算法层一致：

1. **有界**。每个枚举族都按固定词表**零填充**：键集合不随输入增长，一个打错的
   标签无法给指标后端造出高基数炸弹（同一纪律见 ``guard`` 的 ``BOUNDED_*``）。
   表外的键被丢弃而不落进新桶——「未知」本身有固定的位置（``unclassified``）。
2. **匿名**。所有键都是枚举或计数，**没有** token、代理 URL、代理凭据、上游原文。
   这一层的每一个入参都已经是分类结果，不是原始响应。
3. **只读**。快照不改任何计数、不建记录、不发网络请求：连续两次调用逐字节相等。

为什么零填充这件事必须写死：序列「从 0 变 N」与「键不存在」在面板上是两种不同的
东西——前者可告警，后者只能说明这条序列还没被人看见过。少了零填充，一个已经冻结
的计数器和一个没有流量的计数器会画成同一张图。
"""

import time
from typing import Any, Dict

import utils.configs as configs
from utils.antiban import circuit, cooldown, guard

__all__ = ["get_counters_snapshot"]

# 429 归因的作用域。``endpoint`` 是 §5 判定的第三个作用域，本轮签名里不存在
# （见 ``circuit.classify_429``），因此不占位——占位一个永远不会来的键同样是说谎。
_SCOPES = ("account", "node")

# Retry-After 的两种来源（§6：上游给的值是否比梯度更严）。
_WINNERS = ("upstream", "gradient")

# 熔断探针的结果（§6：恢复成功率的分子分母）。
_PROBE_RESULTS = ("success", "fail")

# 能触发 OPEN 的原因词表（``circuit._open_account`` 的调用点并集）。
_OPEN_REASONS = (
    circuit.REASON_RATE_LIMIT,
    circuit.REASON_AUTH_INVALID,
    circuit.REASON_POW,
    circuit.REASON_TURNSTILE,
    circuit.REASON_ARKOSE,
    circuit.REASON_ACCOUNT_UNAVAILABLE,
    circuit.REASON_UPSTREAM_5XX,
    circuit.REASON_NETWORK,
    circuit.REASON_CF_CHALLENGE,
    circuit.REASON_UNCLASSIFIED,
)

# 能触发桶降级的原因词表。
_BUCKET_REASONS = (
    circuit.REASON_CF_CHALLENGE,
    circuit.REASON_RATE_LIMIT,
    circuit.REASON_NETWORK,
)


def _zero_filled(names) -> Dict[str, int]:
    return {name: 0 for name in names}


def get_counters_snapshot() -> Dict[str, Any]:
    """全部计数族的只读快照。形状固定，无参（调用方不需要知道内部家族）。"""
    raw = dict(circuit.get_circuit_stats())

    attribution = _zero_filled(_SCOPES)
    retry_after = _zero_filled(_WINNERS)
    probes = _zero_filled(_PROBE_RESULTS)
    open_reasons = _zero_filled(_OPEN_REASONS)
    bucket_reasons = _zero_filled(_BUCKET_REASONS)
    circuit_events = {"open": 0, "halfopen_entered": 0, "closed": 0}
    upstream: Dict[str, Dict[str, int]] = {}

    for key, count in raw.items():
        family, _sep, label = key.partition(".")
        if family == circuit.EVENT_429_SCOPE:
            if label in attribution:
                attribution[label] += count
        elif family == circuit.EVENT_RETRY_AFTER_WINNER:
            if label in retry_after:
                retry_after[label] += count
        elif family == "circuit_probe":
            if label in probes:
                probes[label] += count
        elif family == circuit.EVENT_CIRCUIT_OPEN:
            if label in open_reasons:
                open_reasons[label] += count
                circuit_events["open"] += count
        elif key == circuit.EVENT_CIRCUIT_HALFOPEN:
            circuit_events["halfopen_entered"] += count
        elif key == circuit.EVENT_CIRCUIT_CLOSED:
            circuit_events["closed"] += count
        elif family == circuit.EVENT_BUCKET_DEGRADED:
            if label in bucket_reasons:
                bucket_reasons[label] += count
        elif ":" in key:
            # ``_count(reason, status)`` 的原始键：reason 是分类枚举、status 是状态码。
            reason, _, status = key.partition(":")
            by_status = upstream.setdefault(reason, {})
            by_status[status] = by_status.get(status, 0) + count
        # 其余（mark_dead.* / revive.* / bucket_unknown 等）不属于本快照的形状：
        # 硬塞进来只会让键集合不再有界。它们各自的归属见 dead 记录与日志。

    states = {"CLOSED": 0, "OPEN": 0, "HALF_OPEN": 0}
    for row in circuit.snapshot_all_circuit_states():
        state = row.get("state")
        if state in states:
            states[state] += 1

    extend_reasons = _zero_filled(sorted(cooldown.EXTEND_REASONS))
    for reason, count in cooldown.get_cooldown_stats()["extend_reasons"].items():
        if reason in extend_reasons:
            extend_reasons[reason] = count

    return {
        "generated_at": time.time(),
        "antiban_enabled": bool(getattr(configs, "enable_antiban", False)),
        "denials": guard.get_admission_observability(
            active=bool(getattr(configs, "enable_antiban", False))
        ),
        "seat_denials": guard.get_seat_denial_observability(),
        "cooldown_extend": extend_reasons,
        "circuit_states": states,
        "circuit_events": {
            "open": circuit_events["open"],
            "open_by_reason": open_reasons,
            "halfopen_entered": circuit_events["halfopen_entered"],
            "closed": circuit_events["closed"],
        },
        "attribution_429": attribution,
        "retry_after_source": retry_after,
        "probe_results": probes,
        "bucket_degraded": bucket_reasons,
        "upstream_errors": upstream,
    }
