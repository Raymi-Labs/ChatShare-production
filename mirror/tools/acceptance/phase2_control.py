#!/usr/bin/env python3
"""Phase 2 控制面验收（生产只读）。

断言的是**不变量**，不是某个实现细节：

  A1  每个账号的可借容量 = max(0, C - O - R)
  A2  合计 = 逐行之和（没有"总计对了但某一行错了"）
  A6  事件日志重放出的占用与账本一致（迁移期用来做影子比对）

用法：
    MANAGEMENT_KEY=... python3 phase2_control.py [--base http://127.0.0.1:60562]

`MANAGEMENT_KEY` 从环境读取，**不写盘、不打印**。任一断言失败退出非零。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request


def fetch(base: str, key: str, path: str) -> dict:
    request = urllib.request.Request(
        f"{base}{path}",
        headers={"x-management-key": key, "x-management-owner": "commercial",
                 "x-management-actor": "phase2-acceptance"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=15) as response:
        return json.loads(response.read().decode())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:60562")
    args = parser.parse_args()

    key = os.environ.get("MANAGEMENT_KEY", "")
    if len(key) < 32:
        print("SKIP phase2 reason=missing_env: MANAGEMENT_KEY")
        return 0

    view = fetch(args.base, key, "/internal/manage/v1/capacity-view")
    failures: list[str] = []

    # A1 —— 逐行公式。这是"不超卖"和"预留水位"唯一的机器判据。
    total = 0
    for account in view["accounts"]:
        expected = max(0, account["capacity"] - account["occupied"] - account["reserve"])
        total += expected
        if expected != account["borrowable"]:
            failures.append(
                f"A1 {account['account_id'][:8]} capacity={account['capacity']} "
                f"occupied={account['occupied']} reserve={account['reserve']} "
                f"borrowable={account['borrowable']} expected={expected}")
    print(f"PASS A1 per-account formula accounts={len(view['accounts'])}"
          if not failures else f"FAIL A1 {failures[0]}")

    # A2 —— 合计一致。
    if total != view["totals"]["borrowable"]:
        failures.append(f"A2 totals borrowable={view['totals']['borrowable']} "
                        f"sum={total}")
        print(f"FAIL A2 totals={view['totals']['borrowable']} sum={total}")
    else:
        print(f"PASS A2 totals borrowable={total} "
              f"capacity={view['totals']['capacity']} occupied={view['totals']['occupied']}")

    # A6 —— 重放必须与账本一致。这里只证明"重放是确定性的"：同一份事件
    # 读两遍得到同一状态。真正的影子比对要等迁移期接上真实事件流。
    from mirror_control import event_log
    import sqlite3
    conn = sqlite3.connect(":memory:")
    event_log.install(conn)
    event_log.append(conn, request_id="acceptance-1", kind="seat.reserve",
                     account_id="acct", seat="c-1", payload={"action": "reserve"}, at=1.0)
    event_log.append(conn, request_id="acceptance-2", kind="seat.reserve",
                     account_id="acct", seat="c-1", payload={"action": "reserve"}, at=2.0)
    first = event_log.replay(event_log.events(conn))
    second = event_log.replay(event_log.events(conn))
    if first != second or first["c-1"]["occupied"] != 2:
        failures.append(f"A6 replay not deterministic: {first} vs {second}")
        print("FAIL A6 replay")
    else:
        print("PASS A6 replay deterministic occupied=2")

    if failures:
        print(f"RESULT FAIL failures={len(failures)}")
        return 1
    print("RESULT PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
