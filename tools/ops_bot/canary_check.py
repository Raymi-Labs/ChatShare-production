#!/usr/bin/env python3
"""Canary 健康比对（Phase 3 · 灰度第二步的自动检查）。

## 它回答什么问题

"切出去的那 10% 有没有变坏？"——不是看 canary 自己好不好，而是**和基线比**。
canary 单独看永远是"有请求、有 5xx"，只有差分才能说明是不是切流造成的。

## 比什么

| 指标 | 判据 |
|---|---|
| 5xx 率 | canary − 基线 > 1 个百分点 → 告警 |
| 发送成功率 | canary 比基线低 > 5 个百分点 → 告警 |
| P95 延迟 | canary > 基线 × 2 → 告警 |
| 请求量 | canary 在窗口内为 0 → 告警（切流没生效） |

**请求量为 0 必须告警**：静默的 canary 看起来和健康的一模一样。

## 生命周期

任务自带过期：`CANARY_DEADLINE`（epoch 秒）之后自动退出并清理自身 cron，
避免灰度结束后留下一个永远在报"canary 没流量"的僵尸体。

## 用法

    CANARY_CONTAINER=chatshare-public-canary-1 \
    BASELINE_CONTAINER=chatshare-public-production-mirror-1 \
    CANARY_DEADLINE=1795200000 \
    python3 canary_check.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

STATE = "/var/lib/chatshare-bot/canary-check.json"
REMIND = 15 * 60
WINDOW = "15m"

CONTAINER = os.environ.get("CANARY_CONTAINER", "")
BASELINE = os.environ.get("BASELINE_CONTAINER", "")
DEADLINE = float(os.environ.get("CANARY_DEADLINE", "0") or 0)

# 阈值。每一条都对应一种"切坏了"的方式。
MAX_5XX_DELTA = 1.0        # 百分点
MAX_SUCCESS_DELTA = 5.0    # 百分点
MAX_LATENCY_RATIO = 2.0
MIN_REQUESTS = 1


def logs(container: str) -> list[dict]:
    """读容器近期结构化日志。解析失败的行直接跳过——它们不是指标。"""
    try:
        raw = subprocess.run(["docker", "logs", "--since", WINDOW, container],
                             capture_output=True, text=True, timeout=60).stdout
    except Exception as error:
        print(f"cannot read {container}: {error}", file=sys.stderr)
        return []
    records = []
    for line in raw.splitlines():
        start = line.find("{")
        if start < 0:
            continue
        try:
            records.append(json.loads(line[start:]))
        except (ValueError, UnicodeError):
            continue
    return records


def metrics(records: list[dict]) -> dict:
    completes = [r for r in records if r.get("event") == "client.complete"]
    total = len(completes)
    server_errors = sum(1 for r in completes
                        if isinstance(r.get("status"), int) and r["status"] >= 500)
    durations = sorted(r.get("duration_ms") or 0 for r in completes)
    p95 = durations[int(len(durations) * 0.95) - 1] if durations else 0
    sends = [r for r in records if r.get("event") == "send.complete"]
    send_ok = sum(1 for r in sends if r.get("status") == 200)
    return {"total": total,
            "error_rate": (server_errors / total * 100) if total else 0.0,
            "p95_ms": p95,
            "sends": len(sends),
            "send_rate": (send_ok / len(sends) * 100) if sends else 100.0}


def load_state() -> dict:
    try:
        with open(STATE) as handle:
            return json.load(handle)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(state, handle)
    os.replace(tmp, STATE)


def main() -> int:
    now = time.time()
    if DEADLINE and now > DEADLINE:
        # 灰度窗口结束：清理自身，不留僵尸告警。
        try:
            os.unlink("/etc/cron.d/chatshare-canary-check")
            print("canary window closed; cron removed")
        except FileNotFoundError:
            print("canary window closed")
        return 0
    if not CONTAINER or not BASELINE:
        print("SKIP canary-check reason=missing_env")
        return 0

    canary = metrics(logs(CONTAINER))
    baseline = metrics(logs(BASELINE))

    problems: list[str] = []
    if canary["total"] < MIN_REQUESTS:
        problems.append(f"canary 无流量（窗口 {WINDOW}）：切流可能未生效")
    else:
        if canary["error_rate"] - baseline["error_rate"] > MAX_5XX_DELTA:
            problems.append(f"5xx 率 canary={canary['error_rate']:.2f}% "
                            f"基线={baseline['error_rate']:.2f}%")
        if baseline["send_rate"] - canary["send_rate"] > MAX_SUCCESS_DELTA:
            problems.append(f"发送成功率 canary={canary['send_rate']:.1f}% "
                            f"基线={baseline['send_rate']:.1f}%")
        if baseline["p95_ms"] and canary["p95_ms"] > baseline["p95_ms"] * MAX_LATENCY_RATIO:
            problems.append(f"P95 canary={canary['p95_ms']}ms "
                            f"基线={baseline['p95_ms']}ms")

    print(f"{'FAIL' if problems else 'PASS'} canary requests={canary['total']} "
          f"err={canary['error_rate']:.2f}% p95={canary['p95_ms']}ms | "
          f"baseline requests={baseline['total']} err={baseline['error_rate']:.2f}% "
          f"p95={baseline['p95_ms']}ms")

    state = load_state()
    if problems:
        recent = [p for p in state.get("alerted", []) if now - p < REMIND]
        if not recent:
            sys.path.insert(0, "/opt/chatshare-bot")
            try:
                import notify
                notify.send("[canary] 灰度异常\n" + "\n".join(problems))
            except Exception as error:
                print(f"alert delivery failed: {error}", file=sys.stderr)
            state["alerted"] = recent + [now]
        save_state(state)
        return 1

    state["alerted"] = []
    save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
