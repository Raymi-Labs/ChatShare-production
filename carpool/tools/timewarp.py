#!/usr/bin/env python3
"""把 demo 用户的到期时间挪一挪，用来肉眼看 Dashboard 的各个状态。

**改的是订单的 paid_at，不是权益的 ends_at。** 因为到期时间是从流水重算的
（`entitlements.replay_on`），直接改缓存字段会被下一次重算覆盖掉——
那样看到的页面不是真实状态，是一个马上就会消失的假象。

用法：python -B tools/timewarp.py -25   （把付款时间往前挪 25 天）
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from carpool import clock                                      # noqa: E402
from carpool import entitlements as ents                       # noqa: E402
from carpool.db import Db                                      # noqa: E402

days = float(sys.argv[1]) if len(sys.argv) > 1 else -25
db = Db(os.environ.get("CARPOOL_DB", "state/carpool.db"))


def work(conn):
    conn.execute("UPDATE orders SET paid_at = paid_at + ? WHERE status='paid'",
                 (int(days * clock.DAY),))
    now = clock.now()
    for row in conn.execute("SELECT entitlement_id FROM entitlements").fetchall():
        ents._apply_replay(conn, row["entitlement_id"], now)
    ents.settle_expiries_on(conn, now)
    return conn.execute(
        "SELECT entitlement_id, state, ends_at, retained_until FROM entitlements"
    ).fetchall()


for row in db.write_now(work):
    print(dict(row), "->", clock.day_of(row["ends_at"]))
