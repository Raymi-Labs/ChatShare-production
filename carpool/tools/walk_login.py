"""Live walk of the **logged-in** pages on the business site.

    WALK_SID=<a session id> browser-use < tools/walk_login.py

The session id is created on the server beforehand (see DEPLOY.md) and passed in
an environment variable — a session id is a credential, so it is not printed
anywhere. `tools/walk_site.py` walks the anonymous half; this one covers
概览 / 公告 / 用量 / 订单 / 账户页，以及「普通用户看不到后台内容」。

Nothing here deletes anything: the deletion form is submitted with a **wrong
password**, which is the case that must not write a row.
"""
from __future__ import annotations

import os
import time

from urllib.parse import urlsplit

# 域**跟着 BASE 走**（和 walk_admin / walklib 一个规矩）：写死成 next.chatshare.tv
# 而实际打 chatshare.tv 的话，cookie 不会带上，整页都是登录页——而
# 「不该出现 X」这类断言会在登录页上**空过**（页面上什么都没有，所以成立）。实测踩到过。
BASE = os.environ.get("WALK_BASE") or "https://next.chatshare.tv"
SID_DOMAIN = urlsplit(BASE).netloc
DELETE_FORM = 'form[action="/account/delete"]'
results: list[tuple[str, bool, str]] = []
_started = False


def check(name: str, ok: bool, note: str = "") -> None:
    results.append((name, bool(ok), note))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{note}]" if note else ""))


def value(expr: str):
    return cdp("Runtime.evaluate", expression=expr,
               returnByValue=True)["result"].get("value")


def open_page(path: str) -> str:
    global _started
    if not _started:
        new_tab(BASE + path)
        _started = True
    else:
        goto_url(BASE + path)
    wait_for_load()
    time.sleep(0.4)
    return value("document.documentElement.outerHTML") or ""


def dom_node(selector: str):
    """按 CSS 选择器找元素，返回 nodeId。

    **可访问性树在这里不够用**：页面上有两个都叫「当前密码」的输入框
    （改密码那个，和注销那个）。按名字找会打中错的那一个，而打错之后
    HTML5 的 `required` 会挡住提交——页面看起来只是「点了没反应」。
    实测踩过一次：走查报「密码不对时没有提示」，而服务端根本没收到请求。
    """
    root = cdp("DOM.getDocument")["root"]["nodeId"]
    return cdp("DOM.querySelector", nodeId=root, selector=selector)["nodeId"] or None


def dom_click(selector: str) -> bool:
    """把元素滚进视野再点。

    两条实测踩过的坑，都在这一小段里：

      * **不滚就点等于没点。** 坐标按视口算，而注销那个按钮在 y=1729、
        视口只有 706 高——点在屏幕外，页面毫无反应。
      * **后台标签里的点不会送达。** 同一个按钮、同一组坐标，未激活时
        一个 click 事件都收不到，激活之后立刻收到。所以交互之前要先
        `activate_tab`（它会让这个标签变到前台，那是看得见的动作，
        所以只在真正要点的这一小段用）。
    """
    node = dom_node(selector)
    if not node:
        return False
    cdp("DOM.scrollIntoViewIfNeeded", nodeId=node)
    time.sleep(0.2)
    q = cdp("DOM.getBoxModel", nodeId=node)["model"]["content"]
    click_at_xy(sum(q[0::2]) / 4, sum(q[1::2]) / 4)
    return True


def dom_type(selector: str, text: str) -> bool:
    if not dom_click(selector):
        return False
    cdp("Input.insertText", text=text)
    return True


def main() -> None:
    sid = os.environ["WALK_SID"]
    cdp("Network.enable")
    cdp("Network.setCacheDisabled", cacheDisabled=True)
    cdp("Network.clearBrowserCookies")
    cdp("Network.setCookie", name="cs_sid", value=sid, domain=SID_DOMAIN,
        path="/", secure=True, httpOnly=True)

    # ---------------------------------------------------------------- 概览
    html = open_page("/dashboard")
    check("带会话能进概览", "进入聊天" in html or "还没有可用的席位" in html)
    check("折叠菜单里有用量和公告",
          'href="/usage"' in html and 'href="/announcements"' in html)

    # ---------------------------------------------------------------- 公告
    html = open_page("/announcements")
    check("公告板能打开", "公告" in html)
    check("空公告板说的是一句人话", "暂时没有公告" in html)

    # ---------------------------------------------------------------- 用量
    html = open_page("/usage")
    check("用量页能打开", "用量" in html)
    check("用量页不编分母", "我们数得到的次数" in html)

    # ---------------------------------------------------------------- 订单
    html = open_page("/orders")
    check("订单列表能打开", "我的订单" in html)
    order_id = value("document.querySelector('a[href^=\"/orders/\"]')"
                     "?.getAttribute('href')?.split('/').pop() || ''")
    if order_id:
        html = open_page(f"/orders/{order_id}")
        check("订单详情能打开且显示订单号", order_id in html)
        check("订单详情的订单号是等宽的（可选中报障）", 'class="mono"' in html)
    else:
        check("订单详情：这个走查账号还没有订单", True, "跳过")

    # ---------------------------------------------------------------- 越权
    # **普通用户打开后台看不到后台内容。**
    # 2026-10-16 起后台有了独立的管理员登录（`admin_sid`）：这里以前判 404，
    # 现在正确的行为是 303 到 `/admin/login`。判据因此改成「看不到后台数据」——
    # 404 和登录页都满足，后台总览不满足。403 仍然不接受：那等于承认
    # 「这里有个东西，只是你没权限」。
    html = open_page("/admin")
    check("普通用户进后台看不到后台内容",
          "总览" not in html
          and ("管理员登录" in html or "Not Found" in html or "找不到" in html),
          "命中登录页" if "管理员登录" in html else "")

    # ---------------------------------------------------------------- 注销入口
    html = open_page("/account")
    check("账户页有注销入口", "注销账号" in html)
    check("注销要打确认词", "注销」两个字" in html)

    # 打开折叠面板，填一个**错的**密码，提交。期望：回到账户页并说明密码不对，
    # 而库里**不新增**任何注销申请——这正是这条走查要证的事。
    activate_tab(current_tab())     # 见 `dom_click` 的第二条：后台标签点不动
    time.sleep(0.4)
    value("[...document.querySelectorAll('details')].at(-1).open = true")
    time.sleep(0.3)
    filled = (dom_type(f'{DELETE_FORM} input[name="password"]',
                       "definitely-not-the-password")
              and dom_type(f'{DELETE_FORM} input[name="confirm"]', "注销"))
    check("注销表单的两个输入框都填上了", filled)
    if filled:
        check("提交按钮点了", dom_click(f'{DELETE_FORM} button[type="submit"]'))
        wait_for_load()
        time.sleep(0.6)
        # **地址里有没有 `?m=`** 是「请求到底发出去了没有」的判据。没有它，
        # 「页面上没有那句话」既可能是服务端答了别的，也可能是根本没提交。
        where = value("location.href") or ""
        check("提交真的发出去了（地址里带 ?m=）", "?m=" in where, where[-18:])
        html = value("document.documentElement.outerHTML") or ""
        check("密码不对时说的是「当前密码不对」", "当前密码不对" in html)
        check("密码不对时账号页仍然正常", "注销申请处理中" not in html)

    print()
    failed = [n for n, ok, _ in results if not ok]
    print(f"{len(results) - len(failed)}/{len(results)} 通过"
          + ("" if not failed else f"，失败：{failed}"))


main()
