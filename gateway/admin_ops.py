"""管理后台分区路由（admin_ops）：访问保护 ``/admin/antiban``（W6-H）、容量规划 ``/admin/capacity``（W6-I）。

单独成模块而不是继续堆进 `gateway/admin.py`：那是所有管理页的枢纽，多个工作项
同时改它必然冲突。分区模块各自持有自己的路由，共享的鉴权/CSRF/渲染约定见
`gateway/admin.py` 与 `templates/admin_base.html`。

规格来源
--------
* ``INTERFACE_DESIGN.md`` §4.4「访问保护」——三块看板：熔断状态分布（含当前 OPEN
  明细：匿名摘要 / 剩余时间 / level / 原因）、请求分析（通过率与拒绝率趋势、
  拒绝原因分解、**Retry-After 来源占比：上游值 vs 梯度值**）、429 归因分布与
  challenge 计数（arkose / turnstile / pow）；块 1 10s 刷新
* §4.5「容量规划」——档位 × 密度容量矩阵（每格「已用/容量」）、售罄预警、
  采购建议、容量拒绝记录（最近 50 条）；**容量判定与下单校验共用同一判据，
  本页只做展示，不引入第二套口径**
* §4.0「信息架构与鉴权」——管理页共用一条左侧导航、同一 layout
* §2.2 / §2.3——单一设计系统、零外部依赖、状态用「形状 + 文案」
* §5.8 / §7——读操作匿名化：账号与节点只以不可逆摘要出现，token / 代理 URL /
  凭据 / 上游原文一律不进页面
* ``BROWSER_ACCEPTANCE.md`` B12（含 10s 刷新与跨页 OPEN 计数一致）、B13

数据只来自既有只读快照，取不到就写「不可用」
--------------------------------------------
* ``utils.antiban.metrics.get_counters_snapshot()`` —— 各计数族（已按固定词表
  零填充）、准入观测、席位分配观测、熔断态分布
* ``utils.antiban.circuit.snapshot_all_circuit_states()`` —— 账号熔断明细
* ``utils.antiban.guard.get_seat_denial_observability()`` —— 席位分配拒绝
* ``utils.seed_lifecycle.snapshot_seat_occupancy()`` —— 席位占用与可售上限

这些快照**只读**：不改熔断态、不动冷却、不建记录、不触发探测或分配。

容量矩阵复用分配与下单判据；采购建议读取近七日创建且已支付订单，包含续费。
容量拒绝记录读取下单侧持久化的最近记录。缺失数据时明确标注不可用。
429 归因目前只产出 account / node，endpoint 作用域仍标注不可用。

页面完全服务端渲染：没有 CDN、没有前端框架、没有图表库（折线由服务端算坐标）。
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import app, templates
import utils.plans as plans
from utils import configs, store
from utils import seed_lifecycle
from utils.Logger import logger
from utils.antiban import circuit, cooldown, guard
from utils.antiban import metrics as antiban_metrics
from gateway import admin

# --------------------------------------------------------------------------- 常量

ANTIBAN_PATH = "/admin/antiban"
CAPACITY_PATH = "/admin/capacity"

#: §4.4 块 1：10s 刷新（B12 步骤 8 按这个间隔断言刷新标记变化）。
ANTIBAN_REFRESH_MS = 10_000
#: 容量页没有刷新节奏要求，沿用总览页的 30s。
CAPACITY_REFRESH_MS = 30_000

#: §4.4 块 2 / 块 3 的时间窗与粒度。计数族本身是**进程累计**值，因此窗口读数靠
#: 采样环两次读数之差得到（与总览页同一做法）；跨度不足时如实标注口径。
WINDOW_S = 3600
GRANULARITY_S = 300
#: 采样环上限：10s 刷新时够覆盖两个小时，环长不随访问量增长。
SAMPLE_MAX = 720

#: 趋势至少要有两个「有流量」的 5 分钟桶才画得出线。
TREND_MIN_POINTS = 2
#: 趋势一次最多画这么多桶（1 小时 / 5 分钟）。
MAX_TREND_POINTS = WINDOW_S // GRANULARITY_S

#: OPEN 明细一次最多列这么多条（计数不受此限，仍是全部）。
OPEN_ROW_LIMIT = 50

#: 不可逆摘要的展示长度：§4.2.2 的「账号匿名摘要（前 8 位）」。
ANON_DISPLAY_CHARS = 8

#: 熔断三态。与 ``metrics`` 的 ``circuit_states`` 同词表。
CIRCUIT_STATES: Tuple[str, ...] = ("CLOSED", "OPEN", "HALF_OPEN")

#: 有界词表一律引用**定义它的模块**的公开常量，不另抄一份字符串字面量 ——
#: 抄一份就会在下次改枚举时静默失配（同一纪律见 ``gateway/admin.py`` 的账号计数）。
OPEN_REASONS: Tuple[str, ...] = (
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
CHALLENGE_REASONS: Tuple[str, ...] = (
    circuit.REASON_ARKOSE,
    circuit.REASON_TURNSTILE,
    circuit.REASON_POW,
)
BUCKET_DEGRADED_REASONS: Tuple[str, ...] = (
    circuit.REASON_CF_CHALLENGE,
    circuit.REASON_RATE_LIMIT,
    circuit.REASON_NETWORK,
)
ATTRIBUTION_SCOPES: Tuple[str, ...] = (circuit.SCOPE_ACCOUNT, circuit.SCOPE_NODE)
RETRY_AFTER_SOURCES: Tuple[str, ...] = ("upstream", "gradient")
PROBE_RESULTS: Tuple[str, ...] = ("success", "fail")
DENIAL_REASONS: Tuple[str, ...] = tuple(guard.BOUNDED_DENIAL_REASONS)
DENIAL_CATEGORIES: Tuple[str, ...] = tuple(guard.DENIAL_CATEGORIES)
SEAT_DENIAL_REASONS: Tuple[str, ...] = tuple(guard.BOUNDED_SEAT_DENIAL_REASONS)
SEAT_DENIAL_CATEGORIES: Tuple[str, ...] = tuple(guard.SEAT_DENIAL_CATEGORIES)
COOLDOWN_EXTEND_REASONS: Tuple[str, ...] = tuple(sorted(cooldown.EXTEND_REASONS))

ENDPOINT_SCOPE_REASON = (
    "本轮 429 归因不产出 endpoint 作用域：circuit.classify_429 只判 account / node"
    "（它需要跨账号/跨请求的聚合状态，阈值与窗口未规定），因此没有可读的计数 —— "
    "写 0 会被读成「端点从来没出过问题」"
)
MATRIX_USED_REASON = (
    "席位快照按档位聚合（by_tier 的键是账号档位 plus/pro），不含密度维度，"
    "拿不到「某档某密度已用多少席」"
)
MATRIX_CAPACITY_REASON = (
    "快照只给全局可售上限（健康账号数 × 每号共享上限），没有按档位 × 密度的容量"
)
PURCHASE_ADVICE_REASON = (
    "近 7 日已支付订单记录不可用"
)
CAPACITY_DENIALS_REASON = (
    "容量拒绝记录暂不可用"
)

#: 采样环里的扁平键（有界，家族前缀 + 词表内标签）。窗口增量按这些键逐一对减。
_ATTEMPTS_KEY = "admission.attempts"
_DENIED_KEY = "admission.denied"

_samples: deque = deque()
_samples_lock = threading.Lock()


# ----------------------------------------------------------------------- 取值助手

def _now() -> float:
    """单一时钟入口。测试替换它就能跨采样点造时间差，不必 sleep。"""
    return time.time()


def _as_float(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _unavailable(reason: str, **fields) -> Dict[str, Any]:
    """一组计数的「不可用」形状：键集合与可用时一致，值为 None。

    键集合不随可用性变化，消费方（模板、B12/B13 的断言）不需要两套解析。
    """
    return {"available": False, "reason": reason, **fields}


def _fmt_mmss(seconds) -> str:
    """退避剩余 → ``mm:ss``（§4.2.2 / §4.4 块 1）。

    向上取整：剩 0.4 秒显示 ``00:00`` 会被读成「已经好了」，而实际还没放开。
    """
    value = _as_float(seconds)
    if value is None:
        return "—"
    if value <= 0:
        return "00:00"
    total = int(value + 0.999)
    return f"{total // 60:02d}:{total % 60:02d}"


def _fmt_clock(ts) -> str:
    value = _as_float(ts)
    if value is None:
        return "—"
    try:
        return time.strftime("%H:%M:%S", time.localtime(value))
    except (TypeError, ValueError, OSError):
        return "—"


def _fmt_span(seconds) -> str:
    value = _as_float(seconds)
    if value is None:
        return "—"
    if value < 120:
        return f"{int(round(value))} 秒"
    if value < 5400:
        return f"{round(value / 60, 1)} 分钟"
    return f"{round(value / 3600, 1)} 小时"


def _share(count: int, total: int) -> Optional[float]:
    """占比。分母为 0 时返回 None（而不是 0.0）——「没有数据」不是「占比为零」。"""
    if total <= 0:
        return None
    return round(count / total, 4)


def _pct(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def _polyline(values: Sequence[float], width: int = 520, height: int = 120) -> str:
    """比率序列 → SVG polyline 点串（服务端算坐标，模板保持哑的）。

    纵轴固定为 0..100%：不同时刻的图可以直接叠着看。锐利折线，不做平滑。
    """
    if len(values) < 2:
        return ""
    step = width / (len(values) - 1)
    return " ".join(
        f"{round(index * step, 2)},{round(height - max(0.0, min(1.0, value)) * height, 2)}"
        for index, value in enumerate(values)
    )


# ------------------------------------------------------------------- 采样与窗口

def reset_samples() -> None:
    """清空采样环（测试与显式复位用）。"""
    with _samples_lock:
        _samples.clear()


def _record_sample(now: float, flat: Dict[str, int], window_s: int = WINDOW_S):
    """把本次读数记进采样环，返回环内副本（老到新）。

    只保留「窗口开始前最近的那一个点」作为基线：全丢光会退化成没有分母的累计值，
    全留会随访问量线性增长。``while`` 的第一个条件保证任何时刻至少有一个基线点。
    """
    with _samples_lock:
        _samples.append((float(now), dict(flat)))
        while len(_samples) > 1 and _samples[1][0] < now - window_s:
            _samples.popleft()
        while len(_samples) > SAMPLE_MAX:
            _samples.popleft()
        return list(_samples)


def _window_delta(samples, flat: Dict[str, int]) -> Dict[str, Any]:
    """累计读数 → 窗口增量。

    三种口径如实标注，绝不用 0 冒充：

    * ``window``  —— 采样环里有窗口起点，增量就是窗口值（``span_s`` 给实际跨度）；
    * ``process`` —— 只有本次读数，给进程累计值并写明它不叫「近 1 小时」；
    * ``none``    —— 计数被复位（出现负增量）：那是证据，不是可以 clamp 掉的噪音。
    """
    if len(samples) < 2:
        return {"basis": "process", "values": dict(flat), "span_s": 0.0,
                "samples": len(samples), "reset": False}
    base_ts, base = samples[0]
    span = round(samples[-1][0] - float(base_ts), 3)
    values = {key: int(count) - int(base.get(key, 0)) for key, count in flat.items()}
    if any(delta < 0 for delta in values.values()):
        return {"basis": "none", "values": None, "span_s": span,
                "samples": len(samples), "reset": True}
    return {"basis": "window", "values": values, "span_s": span,
            "samples": len(samples), "reset": False}


def _trend(samples) -> Dict[str, Any]:
    """拒绝率趋势：按 :data:`GRANULARITY_S` 分桶（§4.4：近 1 小时、5 分钟粒度）。

    每个桶取值 = 该桶内最后一次读数相对它**上一次读数**的增量比率：桶内多采几次
    只是把同一段时间画粗，取最后一次即可；跨桶的增量仍被算进来，所以稀疏采样
    （只有人在看页面时才有点）不会把线画断。服务端算坐标，模板不引图表库。
    """
    points: Dict[int, Dict[str, Any]] = {}
    origin = float(samples[0][0]) if samples else 0.0
    for (t0, prev), (t1, current) in zip(samples, samples[1:]):
        span = float(t1) - float(t0)
        attempts = int(current.get(_ATTEMPTS_KEY, 0)) - int(prev.get(_ATTEMPTS_KEY, 0))
        denied = int(current.get(_DENIED_KEY, 0)) - int(prev.get(_DENIED_KEY, 0))
        if span <= 0 or attempts <= 0 or denied < 0:
            continue
        index = int((float(t1) - origin) // GRANULARITY_S)
        points[index] = {"ts": round(float(t1), 3), "denial_rate": round(denied / attempts, 4),
                         "attempts": attempts}
    series = [points[index] for index in sorted(points)][-MAX_TREND_POINTS:]
    if len(series) < TREND_MIN_POINTS:
        return _unavailable(
            f"有流量的采样区间不足（{len(series)}/{TREND_MIN_POINTS}）：每次读取记一个点，"
            f"至少要有两个 {GRANULARITY_S // 60} 分钟桶才画得出趋势",
            points=[], polyline="", peak=None, span_s=None, count=len(series),
            granularity_s=GRANULARITY_S)
    values = [point["denial_rate"] for point in series]
    return {"available": True, "reason": "", "points": series, "polyline": _polyline(values),
            "peak": max(values), "span_s": round(series[-1]["ts"] - series[0]["ts"], 3),
            "count": len(series), "granularity_s": GRANULARITY_S}


# ------------------------------------------------------------------- 快照 → 扁平键

def _flatten(snapshot: Dict[str, Any]) -> Dict[str, int]:
    """把只读快照里的**计数族**压成一维有界标量字典。

    键集合由词表决定，不随输入增长：某个原因没出现过时它的键仍然在（值为 0），
    「从 0 变 N」与「键不存在」在面板上是两件不同的事。
    """
    flat: Dict[str, int] = {}
    denials = snapshot.get("denials") or {}
    flat[_ATTEMPTS_KEY] = int(denials.get("attempts") or 0)
    flat[_DENIED_KEY] = int(denials.get("denied") or 0)
    for reason in DENIAL_REASONS:
        flat[f"denial.{reason}"] = int((denials.get("by_reason") or {}).get(reason) or 0)
    for category in DENIAL_CATEGORIES:
        flat[f"denial_category.{category}"] = int(
            (denials.get("by_category") or {}).get(category) or 0)

    events = snapshot.get("circuit_events") or {}
    flat["circuit.halfopen_entered"] = int(events.get("halfopen_entered") or 0)
    flat["circuit.closed"] = int(events.get("closed") or 0)
    open_by_reason = events.get("open_by_reason") or {}
    for reason in OPEN_REASONS:
        flat[f"circuit_open.{reason}"] = int(open_by_reason.get(reason) or 0)

    for scope in ATTRIBUTION_SCOPES:
        flat[f"attribution.{scope}"] = int(
            (snapshot.get("attribution_429") or {}).get(scope) or 0)
    for source in RETRY_AFTER_SOURCES:
        flat[f"retry_after.{source}"] = int(
            (snapshot.get("retry_after_source") or {}).get(source) or 0)
    for result in PROBE_RESULTS:
        flat[f"probe.{result}"] = int((snapshot.get("probe_results") or {}).get(result) or 0)
    for reason in BUCKET_DEGRADED_REASONS:
        flat[f"bucket_degraded.{reason}"] = int(
            (snapshot.get("bucket_degraded") or {}).get(reason) or 0)
    for reason in COOLDOWN_EXTEND_REASONS:
        flat[f"cooldown_extend.{reason}"] = int(
            (snapshot.get("cooldown_extend") or {}).get(reason) or 0)
    return flat


def _family(values: Dict[str, int], prefix: str, vocabulary: Sequence[str]) -> List[Dict[str, Any]]:
    """一个计数族的展示行：**按词表**出行，不是按「谁非零」出行。"""
    return [{"key": name, "count": int(values.get(f"{prefix}{name}", 0) or 0)}
            for name in vocabulary]


def _rated(rows: List[Dict[str, Any]], total: int) -> List[Dict[str, Any]]:
    for row in rows:
        row["share"] = _share(row["count"], total)
    return rows


# --------------------------------------------------------------- 熔断（块 1）

def _open_row(row: Dict[str, Any], now: float) -> Dict[str, Any]:
    """一条当前 OPEN 的明细：匿名摘要 / 剩余时间 / level / 原因（§4.4 块 1）。"""
    digest = str(row.get("anon_id") or "")
    short = digest.split(":", 1)[-1][:ANON_DISPLAY_CHARS]
    next_available = _as_float(row.get("next_available")) or 0.0
    seconds = int(math.ceil(next_available - now)) if next_available > 0 else 0
    seconds = max(0, seconds)
    return {
        "anon": short,
        "remaining_s": seconds,
        "remaining_text": _fmt_mmss(seconds),
        "level": int(_as_int(row.get("backoff_level")) or 0),
        "reason": str(row.get("last_error_kind") or "") or "—",
    }


def _circuit_block(rows: Optional[List[Dict[str, Any]]], error: str,
                   now: float) -> Dict[str, Any]:
    """熔断状态分布 + 当前 OPEN 明细。

    两者**来自同一次读取**：``metrics`` 的分布另有一次内部读取，两次读取之间账号
    状态可能变化，页面上就会出现「OPEN 2 条」配一条明细 —— 跨页一致性（B12 步骤 9）
    要求这个计数与号池列表的 OPEN 筛选一致，那么它至少要先与自己一致。
    """
    if error:
        return _unavailable(error, states=[], open_rows=[], open_total=None,
                            open_truncated=0, open_reasons=[])
    states = [{"state": name,
               "count": sum(1 for row in rows if row.get("state") == name)}
              for name in CIRCUIT_STATES]
    open_rows = [_open_row(row, now) for row in rows if row.get("state") == "OPEN"]
    open_rows.sort(key=lambda item: (-item["remaining_s"], item["anon"]))
    return {"available": True, "reason": "", "states": states,
            "open_total": len(open_rows), "open_rows": open_rows[:OPEN_ROW_LIMIT],
            "open_truncated": max(0, len(open_rows) - OPEN_ROW_LIMIT)}


# --------------------------------------------------------------- 请求（块 2）

def _basis_label(basis: str, span_s: float) -> str:
    if basis == "window":
        return f"近 {_fmt_span(span_s)}（设计目标 1 小时；跨度不足时按实际跨度算）"
    if basis == "process":
        return "进程累计（自本次启动；还没有第二个采样点，算不出窗口）"
    return "不可用（计数已复位）"


def _requests_block(effective: Dict[str, int], window: Dict[str, Any],
                    trend: Dict[str, Any], error: str) -> Dict[str, Any]:
    """块 2：比率 + 趋势 + 各计数族。

    「比率算不出来」与「计数族读不出来」是两件事，分开两个可用性标记：
    分母为 0 时比率没有意义（不能写 0%），但拒绝原因、Retry-After 来源、探针结果
    这些**计数**仍然可读 —— 把它们一起标成不可用会把有数据的面板一起关掉。
    """
    base = {"basis": window["basis"], "span_s": window["span_s"],
            "samples": window["samples"],
            "basis_label": _basis_label(window["basis"], window["span_s"]),
            "trend": trend}
    if error or window["values"] is None:
        reason = error or "进程内计数已复位，窗口计数不可用"
        return _unavailable(reason, attempts=None, denied=None, pass_rate=None,
                            denial_rate=None, rates_available=False, rates_reason=reason,
                            reasons=[], categories=[], retry_after=[], retry_total=None,
                            probes=[], probe_total=None, probe_success_rate=None,
                            cooldown_extend=[], bucket_degraded=[],
                            halfopen_entered=None, closed_events=None, **base)

    attempts = int(effective.get(_ATTEMPTS_KEY, 0))
    denied = int(effective.get(_DENIED_KEY, 0))
    if attempts > 0:
        denial_rate = round(denied / attempts, 4)
        # 通过率与拒绝率由同一个值派生（1 - d），相加恒等于 1：面板上的两个
        # 百分比不会因为各自取整而凑不出 100%。
        rates = {"rates_available": True, "rates_reason": "", "attempts": attempts,
                 "denied": denied, "denial_rate": denial_rate,
                 "pass_rate": round(1.0 - denial_rate, 4)}
    else:
        rates = {"rates_available": False, "attempts": attempts, "denied": denied,
                 "pass_rate": None, "denial_rate": None,
                 "rates_reason": "这一段没有准入尝试（分母为 0，比率没有意义）"}

    retry_total = sum(effective.get(f"retry_after.{source}", 0) for source in RETRY_AFTER_SOURCES)
    probe_total = sum(effective.get(f"probe.{result}", 0) for result in PROBE_RESULTS)
    return {
        "available": True, "reason": "", **rates, **base,
        "reasons": _rated(_family(effective, "denial.", DENIAL_REASONS), attempts),
        "categories": _rated(_family(effective, "denial_category.", DENIAL_CATEGORIES), attempts),
        "retry_after": _rated(_family(effective, "retry_after.", RETRY_AFTER_SOURCES),
                              retry_total),
        "retry_total": retry_total,
        "probes": _rated(_family(effective, "probe.", PROBE_RESULTS), probe_total),
        "probe_total": probe_total,
        "probe_success_rate": _share(int(effective.get("probe.success", 0)), probe_total),
        "cooldown_extend": _family(effective, "cooldown_extend.", COOLDOWN_EXTEND_REASONS),
        "bucket_degraded": _family(effective, "bucket_degraded.", BUCKET_DEGRADED_REASONS),
        "halfopen_entered": int(effective.get("circuit.halfopen_entered", 0)),
        "closed_events": int(effective.get("circuit.closed", 0)),
    }


# ------------------------------------------------------------ 429 归因（块 3）

def _attribution_block(effective: Dict[str, int], window: Dict[str, Any],
                       error: str) -> Dict[str, Any]:
    base = {"basis": window["basis"], "span_s": window["span_s"],
            "basis_label": _basis_label(window["basis"], window["span_s"])}
    if error or window["values"] is None:
        return _unavailable(error or "进程内计数已复位，窗口计数不可用",
                            scopes=[], total=None, challenges=[], open_reasons=[], **base)
    total = sum(effective.get(f"attribution.{scope}", 0) for scope in ATTRIBUTION_SCOPES)
    return {
        "available": True, "reason": "",
        "scopes": _rated(_family(effective, "attribution.", ATTRIBUTION_SCOPES), total),
        "total": total,
        "challenges": _family(effective, "circuit_open.", CHALLENGE_REASONS),
        "open_reasons": _rated(_family(effective, "circuit_open.", OPEN_REASONS),
                               sum(effective.get(f"circuit_open.{reason}", 0)
                                   for reason in OPEN_REASONS)),
        **base,
    }


# ------------------------------------------------------------------- 页面构建器

def _collect_antiban() -> Dict[str, Any]:
    """一次请求内唯一的采样点：熔断 / 请求 / 归因三块 + 刷新标记。

    计数是**进程累计**值，采样环靠两次读数之差给出窗口比率，因此一个请求只能采
    一次：分成两次会把窗口压成 0 秒，比率先变成 0/0、再退化成累计值，而面板上
    看起来还像那么回事。
    """
    now = _now()
    error = ""
    snapshot: Dict[str, Any] = {}
    try:
        snapshot = dict(antiban_metrics.get_counters_snapshot() or {})
    except Exception as exc:
        error = f"计数快照不可读（{type(exc).__name__}）"
        logger.error(f"[admin][antiban] counter snapshot unavailable: {type(exc).__name__}")

    circuit_error = ""
    rows: Optional[List[Dict[str, Any]]] = None
    try:
        rows = list(circuit.snapshot_all_circuit_states() or [])
    except Exception as exc:
        circuit_error = f"熔断快照不可读（{type(exc).__name__}）"
        logger.error(f"[admin][antiban] circuit snapshot unavailable: {type(exc).__name__}")

    flat = {} if error else _flatten(snapshot)
    samples = _record_sample(now, flat) if flat else []
    window = _window_delta(samples, flat)
    effective = window["values"] or {}

    enabled = bool(getattr(configs, "enable_antiban", False))
    circuit_block = _circuit_block(rows, circuit_error, now)
    requests = _requests_block(effective, window, _trend(samples), error)
    attribution = _attribution_block(effective, window, error)

    alerts: List[Dict[str, str]] = []
    if not enabled:
        alerts.append({"level": "info", "text": (
            "antiban 未启用：熔断 / 退避 / 节点探测都处于关断状态，"
            "因此计数为 0 是**开关状态**而不是流量事实。")})
    if circuit_block.get("available") and circuit_block["open_total"]:
        alerts.append({"level": "warn", "text": (
            f"{circuit_block['open_total']} 个账号处于 OPEN（熔断），"
            "请查看下方恢复状态；需要验证的账号须先完成处理。")})
    if requests.get("available") and requests.get("denial_rate") is not None \
            and requests["denial_rate"] >= 0.1:
        alerts.append({"level": "warn", "text": (
            f"拒绝率 {_pct(requests['denial_rate'])}（{requests['basis_label']}）"
            f"，分母 {requests['attempts']} 次准入。")})

    from utils import store
    from utils.antiban import protection
    protected_accounts = []
    for account in store.dedupe_accounts(store.list_accounts()):
        token = account['token']
        protected_accounts.append({'label': account.get('real_email') or circuit.anon_id(token),
            'tier': account.get('plan_type') or 'unknown', **protection.describe(token)})
    return {
        "protection_accounts": protected_accounts,
        "generated_at": now,
        "collected_at": _fmt_clock(now),
        "refresh_ms": ANTIBAN_REFRESH_MS,
        "samples": window["samples"],
        "antiban_enabled": enabled,
        "circuit": circuit_block,
        "requests": requests,
        "attribution": attribution,
        "endpoint_reason": ENDPOINT_SCOPE_REASON,
        "alerts": alerts,
    }


def _capacity_matrix(snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """档位 × 密度矩阵。每个格子的两个数字各有出处；没有出处的一半写「不可用」。

    §4.5 的约束是「容量判定与下单校验共用同一个判据函数，本页只做展示，不引入
    第二套口径」。既有快照给不出按密度的已用量，也给不出分档的可售上限 ——
    此时**演算一个近似值才是引入第二套口径**，所以这里留着空位并把原因写在页面上。
    """
    by_tier = (snapshot or {}).get("by_tier") or {}
    readable = snapshot is not None
    rows: List[Dict[str, Any]] = []
    for tier in plans.TIERS:
        phase_counts = by_tier.get(tier) or {}
        # 快照按 users 行聚合：某档没有行 = 该档没有席位（真实的 0），不是「读不到」。
        # 只有快照整体读不到时才是 None。
        # 注意 ``by_tier`` 的每个桶只有相位键、**没有** ``total``（total 只出现在全局
        # ``seats`` 里），所以档位合计由各相位相加得出 —— 直接读 ``total`` 会恒为 0。
        seats = {}
        for phase in ("active", "trial", "holding", "frozen", "other"):
            value = _as_int(phase_counts.get(phase))
            seats[phase] = (0 if value is None else value) if readable else None
        total = sum(seats.values()) if readable else None
        by_sku = ((snapshot or {}).get("by_sku") or {}).get(tier) or {}
        cells = []
        for density in plans.DENSITIES:
            cell = by_sku.get(density) or {}
            used = cell.get("used") if isinstance(cell, dict) else None
            cap = cell.get("capacity") if isinstance(cell, dict) else None
            reason = (cell.get("reason") if isinstance(cell, dict) else "") or ""
            has_source = isinstance(cell, dict) and ("used" in cell or "capacity" in cell)
            cells.append({
                "tier": tier, "density": density,
                "density_label": plans.DENSITY_LABEL.get(density, density),
                "used": used if has_source else None,
                "capacity": cap if has_source else None,
                "vacant": cell.get("vacant") if has_source else None,
                "ok": bool(cell.get("ok")) if has_source else None,
                "reason": reason,
                "label": cell.get("label") if isinstance(cell, dict) else "",
                "used_reason": "" if has_source else MATRIX_USED_REASON,
                "capacity_reason": "" if has_source else MATRIX_CAPACITY_REASON,
            })
        rows.append({
            "tier": tier,
            "label": plans.TIER_LABEL.get(tier, tier),
            "cells": cells,
            "seats": seats,
            "seats_total": total,
        })
    return {
        "available": readable,
        "reason": "" if readable else "席位快照不可读，档位分布无从给出",
        "rows": rows,
        # 不在套餐目录里的档位值（plan_type 为空 / unknown 等）：它们计入相位合计，
        # 却落不进 Plus / Pro 任何一行。不列出来，「合计 2」与「Plus 0 · Pro 0」
        # 会看起来互相矛盾。
        "other_tiers": [
            {"key": key or "（空）", "total": sum(_as_int(value.get(phase)) or 0
              for phase in ("active", "trial", "holding", "frozen", "other"))}
            for key, value in sorted(by_tier.items())
            if key not in plans.TIERS
        ] if readable else [],
        "densities": [{"density": density, "label": plans.DENSITY_LABEL.get(density, density)}
                      for density in plans.DENSITIES],
        "used_reason": MATRIX_USED_REASON,
        "capacity_reason": MATRIX_CAPACITY_REASON,
    }


def _seat_denial_block() -> Dict[str, Any]:
    """席位分配拒绝的按原因计数，与下单容量拒绝记录分开展示。"""
    try:
        observation = dict(guard.get_seat_denial_observability() or {})
    except Exception as exc:
        logger.error(f"[admin][capacity] seat denial snapshot unavailable: {type(exc).__name__}")
        return _unavailable(f"席位分配拒绝快照不可读（{type(exc).__name__}）",
                            attempts=None, denied=None, denial_rate=None,
                            reasons=[], categories=[])
    attempts = int(observation.get("attempts") or 0)
    return {
        "available": True, "reason": "",
        "attempts": attempts,
        "denied": int(observation.get("denied") or 0),
        "denial_rate": observation.get("denial_rate"),
        "reasons": _rated(_family(observation.get("by_reason") or {},
                                  "", SEAT_DENIAL_REASONS), attempts),
        "categories": _rated(_family(observation.get("by_category") or {},
                                     "", SEAT_DENIAL_CATEGORIES), attempts),
        "last_seen": observation.get("reason_last_seen") or {},
    }


def _purchase_advice(matrix: Dict[str, Any], now: int) -> Dict[str, Any]:
    """Estimate depletion from paid order volume; never invent missing capacity."""
    try:
        orders = store.list_orders(strict=True)
    except store.StoreError:
        return {"available": False, "reason": "订单记录暂不可用", "rows": []}
    sold = {}
    for order in orders:
        if order.get("status") != "paid" or not now - 7 * 86400 <= int(order.get("created_at") or 0) <= now:
            continue
        parsed = plans.parse_plan_id(order.get("tier_id") or "")
        if parsed:
            key = parsed[:2]
            sold[key] = sold.get(key, 0) + 1
    rows = []
    for row in matrix["rows"]:
        for cell in row["cells"]:
            vacant = cell.get("vacant")
            if vacant is None or cell.get("reason") == "unconfigured":
                continue
            count = sold.get((cell["tier"], cell["density"]), 0)
            rows.append({"label": row["label"] + " " + cell["density_label"], "sold": count,
                         "vacant": vacant, "days": round(vacant * 7 / count, 1) if count else None})
    return {"available": bool(rows), "reason": "" if rows else "可售席位快照不可用或容量未配置", "rows": rows}


def _collect_capacity() -> Dict[str, Any]:
    """容量规划：全局可售容量（真实）+ 矩阵 / 采购建议 / 拒绝记录（缺口如实标注）。"""
    now = _now()
    snapshot: Optional[Dict[str, Any]] = None
    error = ""
    try:
        snapshot = dict(seed_lifecycle.snapshot_seat_occupancy() or {})
    except Exception as exc:
        error = f"席位快照不可读（{type(exc).__name__}）"
        logger.error(f"[admin][capacity] seat snapshot unavailable: {type(exc).__name__}")

    matrix = _capacity_matrix(snapshot)
    seat_denials = _seat_denial_block()

    if error or snapshot is None:
        occupancy = _unavailable(error or "席位快照不可读", occupied=None, capacity=None,
                                 vacant=None, seats={}, accounts={},
                                 shared_capacity_per_account=None)
        capacity_configured = None
    else:
        occupied = int(snapshot.get("occupied") or 0)
        capacity = int(snapshot.get("capacity") or 0)
        # 上限为 0 在快照里是 fail-closed 的「未配置」（下单侧同样拒绝），
        # 不是「一个席位都卖不了」之外的判断；两者在页面上必须分开。
        capacity_configured = capacity > 0
        occupancy = {
            "available": True, "reason": "",
            "occupied": occupied, "capacity": capacity,
            "vacant": capacity - occupied if capacity_configured else None,
            "seats": snapshot.get("seats") or {},
            "accounts": snapshot.get("accounts") or {},
            "shared_capacity_per_account": snapshot.get("shared_capacity_per_account"),
        }

    sku_alerts: List[Dict[str, str]] = []
    sku_sold = False
    sku_open = False
    sku_unconfigured = False
    for row in matrix.get("rows") or []:
        for cell in row.get("cells") or []:
            reason = cell.get("reason") or ""
            if cell.get("used") is None and cell.get("capacity") is None:
                continue
            if reason == "unconfigured":
                sku_unconfigured = True
            elif cell.get("ok") is False:
                sku_sold = True
                sku_alerts.append({
                    "level": "warn",
                    "text": cell.get("label") or (
                        f"{row.get('label')} {cell.get('density_label')}暂时售罄"
                    ),
                })
            elif cell.get("ok") is True:
                sku_open = True

    sold_out = "unavailable"
    if sku_sold:
        sold_out = "true"
    elif sku_open:
        sold_out = "false"
    elif capacity_configured:
        sold_out = "true" if occupancy["occupied"] >= occupancy["capacity"] else "false"
    configured_attr = "" if capacity_configured is None else str(bool(capacity_configured)).lower()

    alerts: List[Dict[str, str]] = []
    if sku_alerts:
        alerts.extend(sku_alerts)
    elif sold_out == "true":
        alerts.append({"level": "warn", "text": (
            f"全局可售席位已满（{occupancy['occupied']}/{occupancy['capacity']}），"
            "新订单无法开通。")})
    elif sold_out == "false":
        alerts.append({"level": "info", "text": (
            f"全局还有 {occupancy['vacant']} 个可售席位"
            f"（{occupancy['occupied']}/{occupancy['capacity']}）。")})
    else:
        alerts.append({"level": "warn", "text": (
            "共享容量未配置（FLEET_MAX_SHARED_SEEDS_PER_ACCOUNT 为 0）："
            "下单侧是 fail-closed 的，本页与它说同一个数。")})

    denial_rows = []
    denials_available = False
    denials_reason = CAPACITY_DENIALS_REASON
    try:
        denial_rows = list(seed_lifecycle.list_capacity_denials(50) or [])
        denials_available = True
        denials_reason = ""
    except Exception as exc:
        logger.error(f"[admin][capacity] denial log unavailable: {type(exc).__name__}")
        denials_reason = f"容量拒绝记录不可读（{type(exc).__name__}）"

    return {
        "generated_at": now,
        "collected_at": _fmt_clock(now),
        "refresh_ms": CAPACITY_REFRESH_MS,
        "occupancy": occupancy,
        "configured_attr": configured_attr,
        "sold_out": sold_out,
        "matrix": matrix,
        "seat_denials": seat_denials,
        "purchase_advice": _purchase_advice(matrix, now),
        "capacity_denials": {
            "available": denials_available, "reason": denials_reason,
            "limit": 50, "rows": denial_rows,
        },
        "alerts": alerts,
    }


# ---------------------------------------------------------------------- 页面路由

def _page_gate(request: Request) -> Optional[RedirectResponse]:
    """管理页的入口闸门 —— 与 ``/admin``、``/admin/orders`` 等既有页面**逐项相同**。

    * IP 白名单（``require_ip_whitelist``）
    * 未配置 ``ADMIN_PASSWORD`` → 503（后台整体关闭，不因「只是看一眼」而破例）
    * 页面级限流
    * 未通过 cookie / Bearer 判定 → 跳登录页

    没有放宽任何一条：页面与 ``require_admin_auth`` 用的是同一组判定函数，
    差别只在未登录时给页面一个跳转而不是 401。
    """
    admin.require_ip_whitelist(request)
    admin.check_rate_limit(f"admin-page:{admin.get_client_key(request)}", 60, 60)
    if not admin.get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    if not admin.is_admin_authorized(request):
        return RedirectResponse(url=admin.admin_login_path(), status_code=302)
    return None


def _render(request: Request, template: str, payload: Dict[str, Any]) -> HTMLResponse:
    return templates.TemplateResponse(
        template,
        {"request": request, "api_prefix": admin.api_prefix, **payload},
        headers={"Cache-Control": "no-store"},
    )


async def antiban_page(request: Request):
    """访问保护（§4.4）：熔断状态 / 请求分析 / 429 归因三块看板，10s 刷新。"""
    redirect = _page_gate(request)
    if redirect is not None:
        return redirect
    return _render(request, "admin_antiban.html",
                   {"nav_active": "antiban", "antiban": _collect_antiban()})


async def capacity_page(request: Request):
    """容量规划（§4.5）：档位 × 密度矩阵、售罄预警、采购建议、容量拒绝记录。

    只做展示：容量判定的唯一判据在下单与分配路径上，本页不复制它。
    """
    redirect = _page_gate(request)
    if redirect is not None:
        return redirect
    from gateway.admin_inventory import page
    return await page(request)


#: 路径 → 处理器。测试与浏览器验收按路径取同一份入口。
PAGE_HANDLERS: Dict[str, Callable[[Request], Any]] = {
    ANTIBAN_PATH: antiban_page,
    CAPACITY_PATH: capacity_page,
}

for _path, _handler in PAGE_HANDLERS.items():
    app.add_api_route(_path, _handler, methods=["GET"], response_class=HTMLResponse)
    if admin.api_prefix:
        app.add_api_route(f"/{admin.api_prefix}{_path}", _handler, methods=["GET"],
                          response_class=HTMLResponse)
del _path, _handler
