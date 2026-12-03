"""验收专用：进程内算法状态注入（``docs/BROWSER_ACCEPTANCE.md`` §1.5 的 F4 / F5 / F6）。

**为什么需要它**：熔断态、探针占用、节点三态全都**只存在于进程内存**（多 Worker 下的
共享协调层还没做，这是设计里明确的边界）。所以：

  * 外部脚本在**另一个进程**里调 ``circuit.handle_response_error`` 是无效的 ——
    被改的是那个脚本自己的字典，服务端看不见；
  * 直接写 SQLite 同样无效 —— 这些状态从来不落库。

D 组（D1/D2/D3）要测的恰恰是「算法状态变了，界面能不能看见」。没有这条注入路径，
D 组就只能 BLOCKED —— 而在页面上摆一个看起来对的假象然后记为通过，等于把唯一要测的
东西跳过去了。

**两道闸门同时成立才注入**：

  1. ``ACCEPTANCE_FIXTURES`` 指向一份 JSON 规格文件；
  2. ``APP_ENV != production``。

缺一不可。单靠环境变量的话，一次写错的变量名就能在生产机上伪造出熔断态；单靠
「非生产环境」的话，任何本地/预发实例都会在没人要求的时候注入状态。

**与真实路径的关系**：这里调用的都是算法自己的对外函数（``handle_response_error`` /
``maybe_open_halfopen`` / ``admission_gate`` / ``probe_all``），不是绕过它们直接改内部
字段。唯一的例外是 HALF_OPEN 需要把冷却回拨到过去（见 :func:`_open_circuit`），
这属于夹具的时间操作，与既有测试在夹具里清 ``cooldown._account_next_available``
是同一类做法。
"""

from __future__ import annotations
from utils.antiban import state as protection_state

import json
from asyncio import sleep as _latency_sleep
import os
from typing import Any, Dict, List, Optional

from utils import configs
from utils.Logger import logger

# 规格文件的路径。没设 = 不注入任何东西（默认形态）。
ENV_SPEC = "ACCEPTANCE_FIXTURES"

# 生产环境永远是关的，且不可被环境变量覆盖。
_FORBIDDEN_ENVS = frozenset({"production", "prod"})


def spec_path() -> Optional[str]:
    """规格文件路径；未配置或为空返回 None。"""
    raw = os.getenv(ENV_SPEC)
    text = str(raw).strip() if raw is not None else ""
    return text or None


def enabled() -> bool:
    """两道闸门都成立才为真。"""
    if configs.app_env in _FORBIDDEN_ENVS:
        return False
    return spec_path() is not None


def blocked_reason() -> str:
    """``enabled()`` 为假时的人话原因（供启动日志，避免「为什么没生效」的排查）。"""
    if configs.app_env in _FORBIDDEN_ENVS:
        return f"APP_ENV={configs.app_env}（生产环境永不注入）"
    if spec_path() is None:
        return f"{ENV_SPEC} 未设置"
    return ""


# --------------------------------------------------------------------------- 各类夹具

def _open_circuit(token: str, times: int, detail: str) -> Dict[str, Any]:
    """F4：把账号打成 OPEN —— 用真实的错误归因入口，不直接改状态字段。"""
    from utils.antiban import circuit

    for _ in range(max(1, int(times))):
        circuit.handle_response_error(token, None, 429, detail)
    return {"kind": "circuit_open", "token": token,
            "state": circuit.circuit_state(token).value}


def _half_open_circuit(token: str) -> Dict[str, Any]:
    """F5：OPEN 且冷却到期 → HALF_OPEN，并占住那个唯一探针（探针在飞）。

    回拨冷却是夹具对**时间**的操作：真实场景下它由等待发生，验收里不能真等 900 秒。
    """
    from utils.antiban import circuit, cooldown

    _open_circuit(token, configs.circuit_open_threshold, "rate_limited")
    # 把「最早可重试时刻」挪到过去，等价于冷却窗已经走完
    cooldown._account_next_available[protection_state.key(token)] = 0.0
    circuit.maybe_open_halfopen(token)
    reason, _retry, claimed = circuit.admission_gate(token)
    if reason or claimed is None:
        return {"kind": "circuit_halfopen", "token": token,
                "state": circuit.circuit_state(token).value, "probe_claimed": False}
    return {"kind": "circuit_halfopen", "token": token,
            "state": circuit.circuit_state(token).value, "probe_claimed": True}


async def _degrade_node(proxy_url: str, times: int, unusable: bool) -> Dict[str, Any]:
    """F6：节点降级 —— 走真实探测轮次，让状态机自己推出结论。

    ``unusable`` 还要把降级时间往前挪，否则「持续不可用超过阈值」永远等不到。
    """
    from utils import proxy_probe

    async def failed_probe(_url: str) -> bool:
        return False

    for _ in range(max(1, int(times))):
        await proxy_probe.probe_all([proxy_url], failed_probe)

    if unusable:
        node = proxy_probe._nodes.get(proxy_url)
        if node is not None:
            # 让「已持续 degraded」从纪元起算：真实场景下要等 NODE_UNUSABLE_THRESHOLD_S，
            # 验收里不真等。字段名与状态机的口径一致（unusable 的计时从转入 degraded 起算）。
            node.degraded_since = 0.0
            await proxy_probe.probe_all([proxy_url], failed_probe, now=1e12)

    return {"kind": "node_degraded", "proxy_url": proxy_url,
            "state": proxy_probe.node_state(proxy_url)}


# --------------------------------------------------------------------------- 入口

async def _apply_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(entry.get("kind") or "").strip()
    if kind == "circuit_open":
        return _open_circuit(
            str(entry.get("token") or ""),
            entry.get("times") or configs.circuit_open_threshold,
            str(entry.get("detail") or "rate_limited"),
        )
    if kind == "circuit_halfopen":
        return _half_open_circuit(str(entry.get("token") or ""))
    if kind == "pool_probe_latency":
        from gateway import admin_pool
        tokens = entry.get("tokens")
        seconds = float(entry.get("seconds", 2))
        if (not isinstance(tokens, list) or not tokens or
                any(not isinstance(token, str) or not token for token in tokens) or
                not 0.5 <= seconds <= 5):
            raise ValueError("pool_probe_latency requires tokens and 0.5..5 seconds")
        selected = frozenset(tokens)
        original = admin_pool._probe_account
        async def delayed_probe(token, bypass_admission=True):
            if token in selected:
                await _latency_sleep(seconds)
            return await original(token, bypass_admission=bypass_admission)
        admin_pool._probe_account = delayed_probe
        return {"kind": kind, "state": "latency_enabled"}
    if kind == "admission_attempt":
        from utils.antiban import guard
        token = str(entry.get("token") or "").strip()
        if not token:
            raise ValueError("admission_attempt requires a synthetic account token")
        ctx = await guard.acquire_context(token)
        try:
            return {"kind": kind, "state": ctx.denial_reason if ctx.admission_denied else "allowed"}
        finally:
            guard.release_context(ctx)
    if kind == "node_degraded":
        return await _degrade_node(str(entry.get("proxy_url") or ""),
                                   entry.get("times") or configs.node_degrade_threshold,
                                   bool(entry.get("unusable")))
    raise ValueError(f"未知夹具类型：{kind!r}")


async def apply_from_env() -> List[Dict[str, Any]]:
    """启动期入口：读规格文件并逐条注入。**永不抛**（与其它启动钩子同一纪律）。

    单条失败不影响其余条目：一条夹具写错不该让整个验收环境起不来。
    """
    if not enabled():
        return []

    path = spec_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            spec = json.load(handle)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[acceptance] fixture spec unreadable: {type(exc).__name__}")
        return []

    entries = spec.get("fixtures") if isinstance(spec, dict) else None
    if not isinstance(entries, list):
        logger.error("[acceptance] fixture spec must contain a 'fixtures' list")
        return []

    applied: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            result = await _apply_entry(entry)
            applied.append(result)
            logger.info(f"[acceptance] fixture applied: {result.get('kind')} "
                        f"-> {result.get('state')}")
        except Exception as exc:  # noqa: BLE001
            applied.append({"kind": entry.get("kind"), "error": type(exc).__name__})
            logger.error(f"[acceptance] fixture failed: {entry.get('kind')!r} "
                         f"({type(exc).__name__})")
    return applied
