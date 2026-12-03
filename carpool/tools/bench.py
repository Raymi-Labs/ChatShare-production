#!/usr/bin/env python3
"""应用处理耗时。**不含跨太平洋往返**——那是物理，测它没有意义。

测的是「请求到达之后，这个进程花了多久」。打点在本机对本机，
所以网络部分是回环，剩下的基本都是我们自己的时间。

PRD 的线是 50ms。参考量级：mirror-mvp 实测一次页面加载 350ms 里
应用处理只占 17ms，其余全是 RTT（design-v2/06）。

用法：python -B tools/bench.py [次数]
"""
from __future__ import annotations

import os
import statistics
import subprocess
import sys

# 在服务器上量的时候，业务站是被 compose 映射到宿主回环的 60412（见 docker-compose）。
# 写死 8900 会连到「容器里的那个端口」，在宿主上根本没有东西在听——量出来是
# 「全部失败」，而那看起来像站点挂了。
BASE = os.environ.get("BENCH_BASE") or "http://127.0.0.1:8900"
JAR = os.environ.get("BENCH_JAR") or "/tmp/cp-dev/jar.txt"
ROUNDS = int(sys.argv[1]) if len(sys.argv) > 1 else 30

# (名字, 路径, 要不要带登录 cookie)
PAGES = [
    ("落地页", "/", False),
    ("登录页", "/login", False),
    ("概览", "/dashboard", True),
    ("商品页", "/store", True),
    ("订单", "/orders", True),
    ("账户", "/account", True),
]


def timed(path: str, jar: bool) -> tuple[int, float]:
    cmd = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code} %{time_total}"]
    if jar:
        cmd += ["-b", JAR]
    out = subprocess.run(cmd + [BASE + path], capture_output=True, text=True).stdout
    code, seconds = out.split()
    return int(code), float(seconds) * 1000


print(f"每页 {ROUNDS} 次，本机回环\n")
print(f"{'页面':<8} {'状态':<6} {'中位':>8} {'p95':>8} {'最大':>8}")
worst = 0.0
for name, path, jar in PAGES:
    timed(path, jar)                                   # 预热，不计
    samples = []
    for _ in range(ROUNDS):
        code, ms = timed(path, jar)
        samples.append(ms)
    samples.sort()
    p95 = samples[int(len(samples) * 0.95) - 1]
    worst = max(worst, p95)
    print(f"{name:<8} {code:<6} {statistics.median(samples):>7.1f}ms "
          f"{p95:>7.1f}ms {max(samples):>7.1f}ms")

print(f"\n最差 p95 = {worst:.1f}ms，线是 50ms：{'通过' if worst <= 50 else '没过'}")
