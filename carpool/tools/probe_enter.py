"""进不去聊天时，把「卡在哪一步」打出来。

为什么单独有这一份：`enter_chat` 只会说「等到超时还没有输入框」，而这句话
把三件不同的事说成了一件——文档没到、到了但不是登录态、登录态但脚本没跑起来。
判据 1 上这三件的修法完全不一样，所以先分清：

    * 文档：`document.readyState`、长度、有没有 `#prompt-textarea`
    * 登录态：正文里有没有「登录/注册」这类未登录页才有的词
    * 脚本：react 根节点里有没有东西、控制台有没有报错

    BU_CDP_URL=http://127.0.0.1:9344 browser-use < tools/probe_enter.py
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import walklib                                                    # noqa: E402
from walklib import goto, log_in, settle, value                    # noqa: E402

walklib.bind(globals())

log_in(os.environ.get("WALK_LABEL", "mix1"))

# 先把控制台记下来：报错发生在导航过程中，回头再读就晚了。
value("""(() => {
    window.__errs = window.__errs || [];
    if (!window.__errs_hooked) {
        window.__errs_hooked = true;
        addEventListener('error', e => window.__errs.push('error: ' + (e.message || e.type)));
        addEventListener('unhandledrejection', e =>
            window.__errs.push('reject: ' + String(e.reason).slice(0, 120)));
        const oldWarn = console.error;
        console.error = function (...a) { window.__errs.push('console: ' + String(a[0]).slice(0, 120));
                                          return oldWarn.apply(console, a); };
    }
    return 'ok';
})()""")

goto("/dashboard")
settle(2.0)
print("概览上的按钮:",
      [n.get("name", {}).get("value") for n in cdp("Accessibility.getFullAXTree")["nodes"]
       if n.get("role", {}).get("value") == "button"][:8])

started = time.time()
walklib.click_selector('form[action="/chat/enter"] button')
for wait in (3, 6, 10, 20, 35, 60):
    while time.time() - started < wait:
        time.sleep(0.3)
    here = value("location.href")
    state = value("""JSON.stringify({
        ready: document.readyState,
        composer: [...document.querySelectorAll('#prompt-textarea, [contenteditable="true"], textarea')]
            .some(n => { const b = n.getBoundingClientRect();
                         return b.width > 60 && b.height > 10; }),
        root: (() => { const r = document.querySelector('#__next, #root, main');
                       return r ? r.children.length : -1; })(),
        text: document.body ? document.body.innerText.slice(0, 160) : '',
        errs: (window.__errs || []).slice(0, 6),
    })""")
    got = json.loads(state or "{}")
    print(f"\n{time.time() - started:5.1f}s  {str(here)[:60]}")
    print(f"        ready={got.get('ready')} 输入框={got.get('composer')} "
          f"根节点子项={got.get('root')}")
    print(f"        正文: {got.get('text', '')!r}")
    if got.get("errs"):
        print(f"        报错: {got['errs']}")
    if not got.get("composer"):
        # **浏览器自己拿到的是哪一份文档**，以及它是从网上来的还是从自己的缓存里来的。
        # curl 与浏览器拿到的可能不是同一份：这一条就是为分清这个而加的。
        ident = json.loads(value("""JSON.stringify((() => {
            const nav = performance.getEntriesByType('navigation')[0] || {};
            const html = document.documentElement;
            return {
                build: html.getAttribute('data-build'),
                title: document.title,
                inDom: [...document.querySelectorAll('#prompt-textarea, [contenteditable="true"], textarea')]
                    .some(n => { const b = n.getBoundingClientRect();
                         return b.width > 60 && b.height > 10; }),
                transfer: nav.transferSize || 0,
                status: nav.responseStatus || 0,
                dur: Math.round(nav.duration || 0),
                cache: nav.transferSize === 0 ? '缓存里' : '网上',
                scripts: [...document.querySelectorAll('script[src]')].length,
                iframes: [...document.querySelectorAll('iframe')]
                    .map(f => (f.src || '(无源)').slice(0, 50)),
            };
        })())""") or "{}")
        print(f"        文档: build={str(ident.get('build'))[:16]} "
              f"title={str(ident.get('title'))[:30]!r} DOM里有输入框={ident.get('inDom')}")
        print(f"        这一跳: 状态={ident.get('status')} "
              f"字节={ident.get('transfer')}（{ident.get('cache')}） "
              f"用时={ident.get('dur')}ms 脚本标签={ident.get('scripts')}")
        print(f"        iframe: {ident.get('iframes')}")
    if got.get("composer"):
        print("        **输入框起来了**")
        break
