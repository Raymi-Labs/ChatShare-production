"""量一次 `backend-api/apps/sources_dropdown` 的**真实形状**——以号主身份取。

为什么用号主身份：`seat_rule` 里号主是**按构造豁免**的，所以号主拿到的是上游那份
原样的响应；只有先看见它的形状（键名 + 列表长度），才能把 `SeatScoped(... key=...)`
写对——而 `policy.py` 那段注释正好警告过「键名对不上就会既没清空又看起来像成功了」。

切身份用的是镜像自带的那个模拟控件：`/__chatshare/seat/owner`（号主）与
`/__chatshare/seat/seat-1`（回到席位）。**只打键名和长度，不打内容。**
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import walklib                                                   # noqa: E402
from walklib import enter_chat, log_in, value                    # noqa: E402

walklib.bind(globals())

ENDPOINTS = ("/backend-api/apps/sources_dropdown",
             "/backend-api/aip/first-party/eligibility",
             "/backend-api/aip/connectors/links/list_accessible",
             "/backend-api/gizmos/bootstrap")


def shape(value, depth=0):
    """只回键名与长度，不回内容。"""
    if depth > 3:
        return "..."
    if isinstance(value, dict):
        return {k: shape(v, depth + 1) for k, v in list(value.items())[:10]}
    if isinstance(value, list):
        return [f"list[{len(value)}]"] + ([shape(value[0], depth + 1)] if value else [])
    if isinstance(value, str):
        return f"str[{len(value)}]"
    return type(value).__name__


def probe(path: str) -> dict:
    """在页面里取一次，把 JSON 形状算出来（形状函数注入进页面）。"""
    value("""(() => {
        window.__shape = function shape(v, d) {
            d = d || 0;
            if (d > 3) return '...';
            if (Array.isArray(v)) return ['list[' + v.length + ']'].concat(v.length ? [shape(v[0], d + 1)] : []);
            if (v && typeof v === 'object') {
                const out = {};
                Object.keys(v).slice(0, 10).forEach(k => { out[k] = shape(v[k], d + 1); });
                return out;
            }
            if (typeof v === 'string') return 'str[' + v.length + ']';
            return typeof v;
        };
        return 'ok';
    })()""")
    got = value("""(async () => {
        const r = await fetch(%s, {credentials: 'same-origin'});
        const text = await r.text();
        let shape;
        try { shape = window.__shape(JSON.parse(text)); }
        catch (e) { shape = 'NOT JSON: ' + text.slice(0, 60); }
        return JSON.stringify({status: r.status, shape: shape});
    })()""" % json.dumps(path), await_promise=True)
    try:
        return json.loads(got or "{}")
    except ValueError:
        return {"error": str(got)[:80]}


log_in(os.environ.get("WALK_LABEL", "mix1"))
print("进入聊天:", f"{enter_chat():.1f}s")

print("\n--- 以**席位**身份（现在的样子）---")
for path in ENDPOINTS:
    print(f"  {path}: {probe(path)}")

walklib.goto("/__chatshare/seat/owner")
walklib.settle(2.0)
print("\n--- 以**号主**身份（按构造豁免，拿到上游原样）---")
for path in ENDPOINTS:
    print(f"  {path}: {probe(path)}")

walklib.goto("/__chatshare/seat/seat-1")
walklib.settle(2.0)
print("\n（已切回 seat-1）")
