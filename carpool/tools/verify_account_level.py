"""三条账号级接口，以**席位**身份在真机上断言一遍；外加发送后侧栏那一条。

为什么要有这一份：这三条接口以前每次页面加载都被我们自己的规则拒掉（上游是
200，我们回 403），而**拒绝看起来像「界面没这个功能」**——所以它躲过了很久。
所以这里不看「页面能不能用」，直接把三条各自应当是什么样写死：

    sources_dropdown        200，账号那一格空掉，其余字段原样在
    first-party/eligibility 200，body 一个字节都不动（里面没有账号的集合）
    connectors/.../list     200，`links` 空掉

侧栏那一条是另一回事：发送之后**紧跟**着取一次（同一个网址，所以命中我们那份
缓存），把两次的条数和新出现的 id 打出来。到底有没有新建会话由服务器侧决定
（谁认领了新会话，日志里写着），所以这一份只报事实，判定留给人对着日志做——
「条数没变」既可能是「发进了已打开的会话」，也可能是「缓存把新的挡住了」，
光看浏览器分不出来。

    BU_CDP_URL=http://127.0.0.1:9344 browser-use < tools/verify_account_level.py
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import walklib                                                    # noqa: E402
from walklib import enter_chat, log_in, sidebar_items, send, value  # noqa: E402

walklib.bind(globals())

ok = 0
bad = 0


def check(what: str, passed: bool, detail: str) -> None:
    global ok, bad
    print(f"{'PASS' if passed else 'FAIL'}  {what}  [{detail}]", flush=True)
    ok += passed
    bad += not passed


FETCH = """(async () => {
    const r = await fetch(%s, {method: %s, credentials: 'same-origin'%s});
    const text = await r.text();
    let doc = null;
    try { doc = JSON.parse(text); } catch (e) {}
    return JSON.stringify({
        status: r.status,
        keys: doc && typeof doc === 'object' && !Array.isArray(doc)
              ? Object.keys(doc).slice(0, 8) : null,
        sources: doc && doc.entities && doc.entities.access_sources
                 ? Object.keys(doc.entities.access_sources).length : null,
        modes: doc ? !!doc.modes : null,
        links: doc && Array.isArray(doc.links) ? doc.links.length : null,
        finances: doc ? doc.finances : null,
        detail: r.status === 200 ? null : text.slice(0, 60),
    });
})()"""


def fetch(path: str, method: str = "GET", body: str = "null") -> dict:
    # `body` 必须是**字符串**：把它当对象塞进 fetch 会被转成 "[object Object]"，
    # 上游回 422，而我们那层清理规则看不懂就拒——于是看起来像规则没生效，
    # 其实是我把请求发坏了（第一次就是这么误判的）。
    extra = f", body: {json.dumps(body)}, headers: {{'Content-Type': 'application/json'}}" \
        if body != "null" else ""
    got = value(FETCH % (json.dumps(path), json.dumps(method), extra),
                await_promise=True)
    try:
        return json.loads(got or "{}")
    except ValueError:
        return {"status": -1, "detail": str(got)[:60]}


log_in(os.environ.get("WALK_LABEL", "mix1"))
print(f"进入聊天 {enter_chat():.1f}s\n")

print("--- 三条账号级接口（席位身份）---")
got = fetch("/backend-api/apps/sources_dropdown")
check("sources_dropdown 不再被拒", got.get("status") == 200,
      f"状态 {got.get('status')} 键 {got.get('keys')} "
      f"账号的来源 {got.get('sources')} 条 {got.get('detail') or ''}")
check("sources_dropdown 账号那一格是空的", got.get("sources") == 0,
      f"来源 {got.get('sources')} 条")
check("sources_dropdown 其余字段原样在（modes）", got.get("modes") is True,
      f"modes={got.get('modes')}")

got = fetch("/backend-api/aip/first-party/eligibility")
check("eligibility 不再被拒且原样放行", got.get("status") == 200,
      f"状态 {got.get('status')} 键 {got.get('keys')} {got.get('detail') or ''}")
check("eligibility 里没有被动过的集合", got.get("finances") is not None,
      f"finances={got.get('finances')}")

got = fetch("/backend-api/aip/connectors/links/list_accessible", "POST",
            json.dumps({"principals": []}))
check("connectors/links 不再被拒", got.get("status") == 200,
      f"状态 {got.get('status')} 键 {got.get('keys')} {got.get('detail') or ''}")
check("connectors/links 的 links 是空的", got.get("links") == 0,
      f"links {got.get('links')} 条")

print("\n--- 发送之后侧栏跟不跟得上 ---")
before = [str(item.get("id")) for item in sidebar_items() if item.get("id")]
t0 = time.time()
first = send("侧栏核查：只回一个字。")
after = [str(item.get("id")) for item in sidebar_items() if item.get("id")]
print(f"  发送 {'首字 %.1fs' % first if first > 0 else '没有回复'}；"
      f"发之前 {len(before)} 条，发完 0.0s 内再取 {len(after)} 条")
fresh = [cid for cid in after if cid not in before]
print(f"  新出现的: {[c[:8] for c in fresh] or '没有'}")
print(f"  这一段的时刻: {time.strftime('%H:%M:%S', time.localtime(t0))}"
      f"–{time.strftime('%H:%M:%S', time.localtime(time.time()))}（本机）")

print(f"\n{ok}/{ok + bad} 条断言通过")
