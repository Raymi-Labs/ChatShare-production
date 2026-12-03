#!/usr/bin/env python3
"""Phase 3 · 步骤 1：容量影子比对（生产只读）。

## 比什么

同一个账号的"可借容量"，现在有两个实现：

- **旧**：`commerce.capacity_on` 的计算方式 `Σ max(0, LIMITS[policy] - occupied_on(...))`
- **新**：`capacity.view(capacity, occupied, reserve)`

两者唯一的合法差异是**预留水位 `R`**：

```
旧可借(账号) = max(0, C - O)
新可借(账号) = max(0, C - O - R)
```

因此逐账号必须满足：

```
旧 - 新 == R      （当 C - O >= R 时）
旧 - 新 == C - O  （当 C - O < R 时，因为新值被压到 0）
```

任何**其他**差异都说明新实现算错了，必须停下来查，不能"平滑过渡"。

## 为什么这一步零风险

只读：不写账本、不改分配、不影响任何请求。它回答的是"如果现在切，会不会算错"。

## 用法

    docker exec -e PYTHONPATH=/app -w /app <control> python shadow_compare.py
"""
from __future__ import annotations

import os
import sqlite3
import sys

sys.path.insert(0, "/app")

from mirror_control import capacity as seats  # noqa: E402
from mirror_control import commerce

DB = os.environ.get("MIRROR_CONTROL_DB", "/state/mirror.sqlite3")
RESERVE = seats.DEFAULT_RESERVE


def main() -> int:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    now = __import__("time").time()

    rows = conn.execute(
        "SELECT a.account_id, p.pool_policy"
        " FROM accounts a JOIN commerce_policies p USING(account_id)"
        " WHERE p.pool_policy IN ('shared_5','shared_3','exclusive')"
        " ORDER BY a.account_id").fetchall()
    if not rows:
        print("FAIL shadow no accounts with a commercial policy")
        return 1

    diverged = 0
    legacy_total = new_total = 0
    for row in rows:
        capacity = commerce.LIMITS[row["pool_policy"]]
        occupied = commerce.occupied_on(conn, row["account_id"], now)
        legacy = max(0, capacity - occupied)
        view = seats.view(capacity, occupied, RESERVE)
        legacy_total += legacy
        new_total += view.borrowable

        # 唯一合法的差异是预留水位，且只在还有余量时生效。
        expected = max(0, legacy - RESERVE)
        if view.borrowable != expected:
            diverged += 1
            print(f"FAIL {row['account_id'][:8]} policy={row['pool_policy']} "
                  f"C={capacity} O={occupied} legacy={legacy} "
                  f"new={view.borrowable} expected={expected}")

    print(f"{'PASS' if not diverged else 'FAIL'} shadow accounts={len(rows)} "
          f"legacy_total={legacy_total} new_total={new_total} reserve={RESERVE} "
          f"diverged={diverged}")

    # 选择结果也要比：旧规则是"占用最少、并列按 id 升序"（commerce._choose_on），
    # 新规则是"可借最多、并列按 id 升序"。因为可借 = C - O - R，两者必须选中
    # 同一个人。选错了不会报错，只会让某个用户拿到不该拿的账号。
    choices: dict[str, list[tuple[str, int]]] = {}
    for row in rows:
        occupied = commerce.occupied_on(conn, row["account_id"], now)
        choices.setdefault(row["pool_policy"], []).append((row["account_id"], occupied))
    for policy, entries in choices.items():
        capacity = commerce.LIMITS[policy]
        # 旧：只看"没满"，按 (占用, id) 取最小。
        eligible = [(aid, occ) for aid, occ in entries if occ < capacity]
        if not eligible:
            continue
        legacy_pick = min(eligible, key=lambda item: (item[1], item[0]))[0]
        candidates = [seats.Candidate(account_id=aid, capacity=capacity, occupied=occ)
                      for aid, occ in eligible]
        new_pick = seats.select(candidates, reserve=RESERVE)
        if new_pick != legacy_pick:
            diverged += 1
            print(f"FAIL pick policy={policy} legacy={legacy_pick[:8]} "
                  f"new={str(new_pick)[:8]}")
        else:
            print(f"PASS pick policy={policy} account={legacy_pick[:8]}")

    # 合计也必须只差 len(accounts) * R —— 逐行对了但合计错了同样是错。
    expected_total = sum(max(0, commerce.LIMITS[r["pool_policy"]]
                             - commerce.occupied_on(conn, r["account_id"], now)
                             - RESERVE) for r in rows)
    if new_total != expected_total:
        print(f"FAIL shadow totals new={new_total} expected={expected_total}")
        return 1
    print("RESULT PASS" if not diverged else "RESULT FAIL")
    return 0 if not diverged else 1


if __name__ == "__main__":
    raise SystemExit(main())
