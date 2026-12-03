"""Live walk of the business site — milestone 6 + payments.

Run with the browser-use CLI (the only browser automation allowed here):

    cd /Users/Zhuanz/chat-mirror/carpool && browser-use < tools/walk_site.py

It walks `https://next.chatshare.tv` (the staging domain; `chatshare.tv` is still
the old stack until the cutover) and prints one line per check.

An anonymous walk: nothing here writes to the live database, so it is safe to
re-run after every deploy. The logged-in half is `tools/walk_login.py`.

Why a file and not a heredoc: it gets re-run after every deploy, and a check
that lives only in a shell history is a check nobody re-runs.
"""
from __future__ import annotations

BASE = os.environ.get("WALK_BASE") or "https://next.chatshare.tv"

results: list[tuple[str, bool, str]] = []
_started = False


def check(name: str, ok: bool, note: str = "") -> None:
    results.append((name, bool(ok), note))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{note}]" if note else ""))


def value(expr: str):
    """Evaluate in the page and return the value."""
    return cdp("Runtime.evaluate", expression=expr,
               returnByValue=True)["result"].get("value")


def open_page(path: str) -> str:
    """Navigate to a path on the site and return the page's HTML."""
    global _started
    if not _started:
        # The first navigation of a task is `new_tab`; after that the daemon
        # keeps the tab, and re-opening a new one every time leaves a trail.
        new_tab(BASE + path)
        _started = True
    else:
        goto_url(BASE + path)
    wait_for_load()
    time.sleep(0.4)
    return value("document.documentElement.outerHTML") or ""


def main() -> None:
    # **关掉浏览器缓存**：踩过一次——刚部署完，走查报「注册页没有 Turnstile」，
    # 而 curl 拿到的页面是有的。浏览器用的是部署之前缓存的那一份，于是这一遍
    # 走查在报告一个不存在的缺陷，同时**看不见**真正的缺陷。
    cdp("Network.enable")
    cdp("Network.setCacheDisabled", cacheDisabled=True)
    # **还要把上一次留下的登录态清掉。** 浏览器是同一个，上一轮测试（或者
    # 上一次人工操作）留下的 cs_sid 会让 `/` 和 `/register` 直接 303 到概览——
    # 于是「首页讲的是结果」报失败，而首页根本没被加载过。实测踩到：
    # `/forgot` 和 `/status` 通过（它们不查登录），只有带登录态才有差别的
    # 那几个失败，这个形状就是线索。
    cdp("Network.clearBrowserCookies")
    cdp("Storage.clearDataForOrigin", origin=BASE, storageTypes="all")

    # ---------------------------------------------------------------- 匿名页
    html = open_page("/")
    check("首页讲的是结果", "只看得到自己的对话" in html)

    html = open_page("/status")
    check("状态页三行都在", all(w in html for w in ("网站", "聊天服务", "席位")))
    check("状态页不承诺上游状态", "不显示上游" in html)

    html = open_page("/help")
    check("帮助页说清关闭了哪些功能", "拼车关闭了哪些功能" in html)

    html = open_page("/robots.txt")
    check("robots 挡住私有页面", "Disallow: /account" in html)
    check("robots 不暴露内部接口", "/internal" not in html)
    check("robots 指向 sitemap",
          f"Sitemap: {BASE}/sitemap.xml" in html)

    html = open_page("/sitemap.xml")
    check("sitemap 是 XML 地图", "<urlset" in html)
    check("sitemap 不列登录后的页面",
          "/account" not in html and "/orders" not in html)

    # ---------------------------------------------------------------- 人机验证
    html = open_page("/register")
    check("注册页载入了 Turnstile 小组件", "cf-turnstile" in html)
    check("注册页引到了 Cloudflare 的脚本",
          "challenges.cloudflare.com/turnstile" in html)
    key = value("document.querySelector('.cf-turnstile')"
                "?.getAttribute('data-sitekey') || ''")
    check("站点密钥写进了页面（公开的那一半）", bool(key), str(key)[:14] + "…")

    html = open_page("/login")
    check("登录页也有那个小组件", "cf-turnstile" in html)

    html = open_page("/forgot")
    check("找回密码页也有那个小组件", "cf-turnstile" in html)

    # ---------------------------------------------------------------- 商品页
    html = open_page("/store")
    # **两个档位 × 三个车型 = 六行**（18 项 = 2 档 × 3 车型 × 3 时长；
    # Free 是免费车队，不在商店里卖）。比数「还剩」可靠：售罄那一行没有它。
    check("商品页六个车型行都在", html.count("ent ent--") == 6,
          f"count={html.count('ent ent--')}")
    check("Pro 不再是售罄", "ent--pro" in html)

    print()
    failed = [n for n, ok, _ in results if not ok]
    print(f"{len(results) - len(failed)}/{len(results)} 通过"
          + ("" if not failed else f"，失败：{failed}"))


main()
