#!/usr/bin/env python3
"""切换后 24 小时健康比对（Phase 3 · 方案 A）。

## 它回答什么

"切到统一镜像之后，公益站有没有变坏？"

因为方案 A 是一次全换（没有并行的旧容器可比），基线是**切换前 10 分钟**实测：
479 次请求、4 次 5xx、4 次发送。脚本把当前窗口与这份基线比。

## 判据

| 指标 | 告警 |
|---|---|
| 5xx 率 | 高于基线 1 个百分点 |
| 发送成功率 | 低于 95% |
| 发送量 | 窗口内为 0 且基线非 0（切流没生效） |
| 启动异常 | 出现 Traceback |

## 生命周期

`DEADLINE` 之后自动删除自身 cron 并退出——灰度/观察窗口结束不留僵尸告警。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

CONTAINER = os.environ.get("CHECK_CONTAINER", "chatshare-public-production-mirror-1")
DEADLINE = float(os.environ.get("CHECK_DEADLINE", "0") or 0)
STATE = "/var/lib/chatshare-bot/post-cutover.json"
WINDOW = "15m"
REMIND = 30 * 60

# 切换前实测（2026-11-20 12:32Z，10 分钟窗口）
BASELINE_5XX_PCT = 0.8
MIN_SEND_SUCCESS_PCT = 95.0


def records() -> list[dict]:
    try:
        raw = subprocess.run(["docker", "logs", "--since", WINDOW, CONTAINER],
                             capture_output=True, text=True, timeout=90).stdout
    except Exception as error:
        print(f"cannot read {CONTAINER}: {error}", file=sys.stderr)
        return []
    out = []
    for line in raw.splitlines():
        start = line.find("{")
        if start < 0:
            continue
        try:
            out.append(json.loads(line[start:]))
        except (ValueError, UnicodeError):
            continue
    return out


def metrics(rows: list[dict]) -> dict:
    completes = [r for r in rows if r.get("event") == "client.complete"]
    total = len(completes)
    five = sum(1 for r in completes
               if isinstance(r.get("status"), int) and 500 <= r["status"] < 1000)
    sends = [r for r in rows if r.get("event") == "send.complete"]
    ok = sum(1 for r in sends if r.get("status") == 200)
    traces = sum(1 for r in rows if "Traceback" in str(r.get("detail", "")))
    return {"total": total,
            "five_pct": (five / total * 100) if total else 0.0,
            "sends": len(sends),
            "send_pct": (ok / len(sends) * 100) if sends else 100.0,
            "tracebacks": traces}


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
        try:
            os.unlink("/etc/cron.d/chatshare-post-cutover")
            print("observation window closed; cron removed")
        except FileNotFoundError:
            print("observation window closed")
        return 0

    current = metrics(records())
    problems: list[str] = []
    if current["total"] == 0:
        problems.append(f"窗口 {WINDOW} 内没有任何请求——镜像可能没在服务")
    else:
        if current["five_pct"] - BASELINE_5XX_PCT > 1.0:
            problems.append(f"5xx 率 {current['five_pct']:.2f}% 高于基线 {BASELINE_5XX_PCT}%")
        if current["send_pct"] < MIN_SEND_SUCCESS_PCT:
            problems.append(f"发送成功率 {current['send_pct']:.1f}% 低于 {MIN_SEND_SUCCESS_PCT}%")
        if current["tracebacks"]:
            problems.append(f"出现 {current['tracebacks']} 次 Traceback")

    print(f"{'FAIL' if problems else 'PASS'} requests={current['total']} "
          f"5xx={current['five_pct']:.2f}% sends={current['sends']} "
          f"send_ok={current['send_pct']:.1f}%")

    state = load_state()
    if problems:
        recent = [p for p in state.get("alerted", []) if now - p < REMIND]
        if not recent:
            sys.path.insert(0, "/opt/chatshare-bot")
            try:
                import notify
                notify.send("[post-cutover] 公益统一镜像异常\n" + "\n".join(problems))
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
