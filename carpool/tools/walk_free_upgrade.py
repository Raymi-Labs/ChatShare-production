"""Live walk of the two doors added today: the free seat and the upgrade.

    BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/walk_free_upgrade.py

Sessions come from files under /tmp/walks (created on the server; see
DEPLOY.md) -- a session id is a credential, so nothing here prints one.

The two scenarios are staged on the live database beforehand:

* `boss@chatshare.invalid` holds no ticket at all, so the dashboard offers
  the free seat;
* `walk-a@` and `walk-b@` share one 3-seat car, so the upgrade from `walk-a`
  must take the "move to an empty account" branch rather than upgrading in
  place. That branch is the one with the reservation and the read-only
  conversations, which is exactly what cannot be judged from a unit test.

**Nothing here pays anything.** The upgrade walk stops at the cashier page:
the money step belongs to the user.
"""
from __future__ import annotations

import os
import pathlib
import time
from urllib.parse import urlsplit

# 域和 walk_admin / walklib 一个规矩：默认测试域，切到生产域走一遍时用环境变量覆盖。
# 写死过一次，代价是打生产域名时整页都是登录页，而「不该出现 X」这类断言**空过**。
BASE = os.environ.get("WALK_BASE") or "https://next.chatshare.tv"
SIDS = pathlib.Path(os.environ.get("WALK_DIR", "/tmp/walks"))
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, note: str = "") -> None:
    results.append((name, bool(ok), note))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{note}]" if note else ""))


def value(expr: str):
    return cdp("Runtime.evaluate", expression=expr,
               returnByValue=True)["result"].get("value")


def log_in(label: str) -> None:
    """用服务器上做好的会话进站。**每次先清 cookie**：上一个用户的 cookie
    留着的话，第二个场景会在第一个人的身份下走。"""
    sid = (SIDS / f"{label}.sid").read_text().strip()
    cdp("Network.clearBrowserCookies")
    cdp("Network.setCacheDisabled", cacheDisabled=True)
    # 域**跟着 BASE 走**（写死过一次：打生产域名时 cookie 带不上，整页都是登录页，
    # 而「不该出现 X」那类断言在登录页上**空过**）。见 walk_admin 里同一处。
    cdp("Network.setCookie", name="cs_sid", value=sid,
        domain=urlsplit(BASE).netloc, path="/", secure=True, httpOnly=True)


def open_page(path: str) -> str:
    goto_url(BASE + path)
    wait_for_load()
    time.sleep(0.5)
    return value("document.documentElement.outerHTML") or ""


def find_button(text: str):
    """按可访问性树找按钮。返回 (backendNodeId, 名字)。

    坐标从 `DOM.getBoxModel` 取中心——**不靠截图猜**。
    """
    nodes = cdp("Accessibility.getFullAXTree")["nodes"]
    for node in nodes:
        if node.get("role", {}).get("value") != "button":
            continue
        name = node.get("name", {}).get("value", "")
        if text in name and node.get("backendDOMNodeId"):
            return node["backendDOMNodeId"], name
    return None, ""


def click_button(text: str) -> bool:
    """把按钮滚进视野，激活它所在的标签，再点它的中心。

    三件事都不可省：点在视口外不生效、点在后台标签里不生效（实测过），
    而坐标不滚进视野算出来是负数。
    """
    node_id, name = find_button(text)
    if node_id is None:
        return False
    activate_tab(current_tab())
    cdp("DOM.scrollIntoViewIfNeeded", backendNodeId=node_id)
    time.sleep(0.3)
    box = cdp("DOM.getBoxModel", backendNodeId=node_id)["model"]["content"]
    x = (box[0] + box[2]) / 2
    y = (box[1] + box[5]) / 2
    click_at_xy(x, y)
    wait_for_load()
    time.sleep(0.6)
    return True


# ---------------------------------------------------------------- 免费席位

log_in("boss")
body = open_page("/dashboard")
check("没票的人在概览上看到免费入口", "领一个免费席位" in body)
check("免费入口上不写「升独享」", 'href="/upgrade/' not in body)

if not click_button("领一个免费席位"):
    check("点得到那个按钮", False, "可访问性树里找不到")
else:
    # **先看落地的这一页**：提示语在 URL 里（`?m=freedone`），再导航一次就没了。
    body = value("document.documentElement.outerHTML") or ""
    check("领完的页面说了结果", "免费席位领到了" in body)
    body = open_page("/dashboard")
    check("卡片叫「免费席位」", "免费席位" in body, "而不是 Free · 5 人拼车")
    check("能进聊天", "进入聊天" in body)
    check("免费席位没有升级入口", 'href="/upgrade/' not in body)
    check("再点一次就说已经有了", click_button("领一个免费席位") is False,
          "按钮应该已经不在了")

# ---------------------------------------------------------------- 升独享

log_in("a")
body = open_page("/dashboard")
check("拼车的人有升独享入口", 'href="/upgrade/' in body)
upgrade_href = value("""(() => { const a = document.querySelector('a[href^="/upgrade/"]');
                                 return a ? a.getAttribute('href') : ''; })()""")

if upgrade_href:
    body = open_page(upgrade_href)
    check("升级页说要补的差价", "要补的差价" in body)
    check("车上有别人时说清要换号", "换到一个空号上" in body)
    check("车上有别人时不说「原地升级」", "原地升级" not in body)
    check("还没付款就不改到期时间", "到期时间不变" in body)

    if click_button("去付款"):
        body = value("document.documentElement.outerHTML") or ""
        check("落到付款页", "/pay/o_" in value("location.pathname") or
              "/pay/" in value("location.pathname"))
        check("付款页写的是独享升级", "独享升级（从 3 人车）" in body)
        check("付款页是收银台而不是模拟按钮", "去支付宝付款" in body)
        check("升级单不说「席位放回去」", "席位放回去" not in body)
        check("金额是差价而不是整张票的价", "51" not in body.split("金额")[1][:200]
              if "金额" in body else False, "差价应该远小于 ¥51")

print()
bad = [name for name, ok, _ in results if not ok]
print(f"{len(results) - len(bad)}/{len(results)} 通过")
if bad:
    print("没过：", *bad, sep="\n  ")
