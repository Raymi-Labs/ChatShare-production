"""冷加载到底传了多少字节——先看浏览器肯不肯报这个数。

判据是「冷加载 ≤ 8MB」，而 `transferred()` 一直是 0.0：它加的是
`transferSize`，而跨源资源（没有 `Timing-Allow-Origin`）的三个尺寸字段
**一律报 0**，这是浏览器的隐私规则、不是页面没传东西。所以先量一次三个字段
各自的和，以及最大的几条是谁、算不算跨源。

    MEASURE_HERE=1 browser-use < tools/probe_bytes.py
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import walklib                                                    # noqa: E402
from walklib import enter_chat, log_in, settle, value              # noqa: E402

walklib.bind(globals())

COLD = os.environ.get("MEASURE_COLD", "1") == "1"

log_in(os.environ.get("WALK_LABEL", "mix1"))
walklib.goto("/dashboard")
settle(2.0)
cdp("Network.setCacheDisabled", cacheDisabled=COLD)
value("performance.clearResourceTimings()")
took = enter_chat()
settle(2.0)
print(f"进入聊天 {took:.1f}s，缓存禁用={COLD}\n")

got = value("""(() => {
    const rs = performance.getEntriesByType('resource');
    const nav = performance.getEntriesByType('navigation')[0] || {};
    const by = {};
    rs.forEach(r => {
        const k = r.initiatorType || 'other';
        by[k] = (by[k] || 0) + (r.encodedBodySize || 0);
    });
    const staticKinds = ['script', 'link', 'css', 'img', 'image', 'font',
                         'other', 'beacon', 'iframe'];
    const statics = rs.filter(r => staticKinds.includes(r.initiatorType || 'other'))
                      .reduce((n, r) => n + (r.encodedBodySize || 0), 0);
    const sum = f => Math.round(rs.reduce((n, r) => n + (r[f] || 0), 0));
    const top = rs.slice().sort((a, b) =>
        (b.encodedBodySize || 0) - (a.encodedBodySize || 0)).slice(0, 6)
        .map(r => ({name: r.name.replace(location.origin, '').slice(0, 56),
                    kind: r.initiatorType,
                    encoded: r.encodedBodySize || 0}));
    return JSON.stringify({
        count: rs.length, document: nav.encodedBodySize || 0,
        statics: Math.round(statics), by: by, transfer: sum('transferSize'),
        encoded: sum('encodedBodySize'), decoded: sum('decodedBodySize'),
        top: top});
})()""")
doc = json.loads(got or "{}")
mb = lambda n: n / 1024 / 1024
print("资源条目", doc.get("count"))
print(f"  文档本身（压缩后）      {mb(doc.get('document', 0)):.2f} MB")
print(f"  静态资源合计（窄口径）  {mb(doc.get('statics', 0)):.2f} MB")
print(f"  **窄口径总计**          {mb(doc.get('statics', 0) + doc.get('document', 0)):.2f} MB"
      "   <- 判据 4 历史上量的就是这个口径")
print(f"  整页（含接口/图片）     "
      f"{mb(doc.get('encoded', 0) + doc.get('document', 0)):.2f} MB")
print(f"  解码后（参考）          "
      f"{mb(doc.get('decoded', 0) + doc.get('document', 0)):.2f} MB")
print("\n按类型（压缩后）：")
for kind, size in sorted(doc.get("by", {}).items(), key=lambda kv: -kv[1]):
    print(f"  {kind:14s} {mb(size):6.2f} MB")
print("\n最大的几条：")
for row in doc.get("top", []):
    print(f"  {row['kind']:12s} encoded={row['encoded']:>8d}  {row['name']}")
