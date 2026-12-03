"""走一遍后台（独立的管理员用户名密码登录）。

    WALK_ADMIN_USER=... WALK_ADMIN_PASSWORD=... browser-use < tools/walk_admin.py

后台是**运营每天要用的东西**，所以这一遍走的不是「页面存在」，而是
「那一页上有没有他需要的东西」：待办数、用户、订单、号池（含配置卡）、
十八项商品、公告表单、审计、日志。

**登录这一遍是真的走登录框**：填用户名和密码、提交、落到总览。
2026-10-17 后台改成独立管理员登录（`admin_sid`），这件事唯一可靠的验收
就是从这里进一次——会话由服务器上现建（见 DEPLOY.md）时，登录框那条路
一行都没被走过。

凭据从环境变量进来，**不打印**。
"""
from __future__ import annotations

import json
import os
import time
from urllib.parse import urlsplit

# 和 walklib 一个规矩：默认是测试域名，切到生产域名走一遍时用环境变量覆盖。
BASE = os.environ.get("WALK_BASE") or "https://next.chatshare.tv"
results: list[tuple[str, bool, str]] = []
_started = False


def check(name: str, ok: bool, note: str = "") -> None:
    results.append((name, bool(ok), note))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{note}]" if note else ""))


def value(expr: str):
    return cdp("Runtime.evaluate", expression=expr,
               returnByValue=True)["result"].get("value")


def open_page(path: str, expect: int = 200) -> str:
    global _started
    if not _started:
        new_tab(BASE + path)
        _started = True
    else:
        goto_url(BASE + path)
    wait_for_load()
    time.sleep(0.35)
    html = value("document.documentElement.outerHTML") or ""
    if expect:
        status = value("performance.getEntriesByType('navigation')[0]"
                       "?.responseStatus || 0")
        del status
    return html


def _submit_notice(title: str, body: str, state: str, banner: bool) -> bool:
    return bool(value("""(() => {{
        const f = document.querySelector('form[action="/admin/announcements"]');
        if (!f) return 0;
        f.querySelector('input[name=title]').value = {};
        f.querySelector('textarea[name=body]').value = {};
        f.querySelector('input[name=banner]').checked = {};
        const button = [...f.querySelectorAll('button[name=state]')]
            .find(b => b.value === {});
        f.requestSubmit(button);
        return 1;
    }})()""".format(json.dumps(title), json.dumps(body),
               "true" if banner else "false", json.dumps(state))))


def _first_withdraw_id() -> str:
    return str(value("""(() => {const f = [...document.querySelectorAll('form[action*="/withdraw"]')];
        return f.length ? f[0].getAttribute('action').split('/')[3] : ''})()""") or "")


def _withdraw(aid: str) -> bool:
    return bool(value(f"""(() => {{
        const f = document.querySelector('form[action="/admin/announcements/{aid}/withdraw"]');
        if (!f) return 0;
        f.requestSubmit();
        return 1;
    }})()"""))


def notices(passenger: bool) -> None:
    """**真发一条，再撤回。** 「页面存在」不等于「这条通路能用」。

    分两趟走，因为公告有两条独立的出口，而它们各有一个**只有真发才知道**的坑：

      * **草稿必须不漏**（`/announcements` 和概览页都不该出现）。存草稿是「我先
        写一下」的那个动作，它要是漏出去，等于给所有人看了一条没写完的公告。
      * **发布之后两个出口都要有**：公告板（`/announcements`）和概览页那一条
        （`banner=1`）。只验一个的话，另一个坏了看不出来。

    最后**撤回**，而且草稿那条也撤回：这一期的决定是公告板留空，走查留下的东西
    必须收干净，否则线上就挂着一条「看到请忽略」的公告给真实用户看。
    """
    open_page("/admin/announcements")
    stamp = int(time.time())

    draft = f"走查用的草稿 {stamp}（看到请忽略）"
    check("存了一条草稿", _submit_notice(draft, "走查草稿，不该出现在任何用户看得到的地方。",
                                        "draft", banner=True))
    time.sleep(1.3)
    check("草稿不在公告板上", draft not in open_page("/announcements"))
    check("草稿不在概览页上", draft not in open_page("/dashboard"))
    open_page("/admin/announcements")
    aid = _first_withdraw_id()
    check("草稿也有撤回入口", bool(aid), aid)
    if aid:
        check("草稿撤回了", _withdraw(aid))
        time.sleep(1.0)

    live = f"走查用的公告 {stamp}（看到请忽略）"
    open_page("/admin/announcements")
    check("发布了一条公告", _submit_notice(live, "后台走查自动发的，用来验证发布这条链路。",
                                          "published", banner=True))
    time.sleep(1.3)
    html = open_page("/admin/announcements")
    check("发布之后后台列表里有它", live in html)
    aid = _first_withdraw_id()
    check("列表里给出了撤回入口", bool(aid), aid)

    if passenger:
        check("公告板上有它", live in open_page("/announcements"))
        check("概览页弹了这一条", live in open_page("/dashboard"))
    else:
        print("SKIP  公告板/概览页：这次没有乘客会话（WALK_SID），"
              "那两页会跳到登录页，而「没有这条公告」在登录页上空过")

    # **撤回之前必须回到后台那一页。** 上面两次 open_page 已经把页面换成公告板和
    # 概览了，撤回表单早就不在 DOM 里——第一次跑就是这么错的：`_withdraw` 找不到
    # 表单、静默返回 0，而我只看了「撤回之后」那两条断言红，差点去查后端。
    # 所以这里既回页面，也**断言提交本身发生了**。
    open_page("/admin/announcements")
    if aid:
        check("公告撤回了", _withdraw(aid))
        time.sleep(1.3)
        if passenger:
            check("撤回之后公告板恢复成空的",
                  live not in open_page("/announcements"))
            check("概览页不再弹它", live not in open_page("/dashboard"))


def login() -> bool:
    """真的走一次登录框。见模块文档。"""
    cdp("Network.clearBrowserCookies")
    open_page("/admin/login")
    filled = value("""(() => {{
        const f = document.querySelector('form[action="/admin/login"]');
        if (!f) return 0;
        f.querySelector('input[name=username]').value = {};
        f.querySelector('input[name=password]').value = {};
        f.requestSubmit();
        return 1;
    }})()""".format(json.dumps(os.environ["WALK_ADMIN_USER"]),
               json.dumps(os.environ["WALK_ADMIN_PASSWORD"])))
    if not filled:
        return False
    time.sleep(1.2)
    wait_for_load()
    html = value("document.documentElement.outerHTML") or ""
    return "今天的订单" in html


def _passenger_session() -> bool:
    """同一个浏览器里再放一个**乘客**会话（`cs_sid`），如果给了 `WALK_SID`。

    2026-10-17 之后管理员会话是另一族 cookie（`admin_sid`），**它不再等于
    一个乘客登录**。所以「公告发布之后，乘客的公告板和概览页都能看到」
    这件事，光有后台登录是验不了的：那两个页面会把人送到登录页，而
    「页面上没有这条公告」在登录页上**空过**（页面上什么都没有）。
    两族 cookie 名字不同，可以同时存在——这里放的是走查乘客那个会话。
    """
    sid = os.environ.get("WALK_SID", "")
    if not sid:
        return False
    cdp("Network.setCookie", name="cs_sid", value=sid, domain=urlsplit(BASE).netloc,
        path="/", secure=True, httpOnly=True)
    return True


def main() -> None:
    cdp("Network.enable")
    cdp("Network.setCacheDisabled", cacheDisabled=True)
    check("管理员用户名密码登录成功", login())
    passenger = _passenger_session()

    html = open_page("/admin")
    check("总览能打开", "总览" in html and "今天的订单" in html)
    check("导航上有待办这一项", "待办" in html)
    check("总览给的是能追下去的数字", "号池" in html and "三天内到期" in html)

    html = open_page("/admin/users")
    check("用户页有搜索框", 'name="q"' in html and "邮箱或 user_id" in html)
    check("用户页列出了人", html.count("/admin/users/u_") >= 1,
          f"count={html.count('/admin/users/u_')}")

    html = open_page("/admin/orders")
    check("订单页能打开", "订单" in html)
    check("订单页可以按渠道流水号搜", "渠道流水号" in html)

    html = open_page("/admin/pool")
    check("号池页列出了号", html.count("account_id") >= 1 or "e27a3a25" in html)
    check("号池页每辆车都有配置凭据的入口", "配置凭据与代理" in html)
    check("配置卡按字段分开（一项一个框）",
          'name="session_token_v2"' in html and 'name="user_agent"' in html
          and 'name="proxy"' in html)
    check("凭据框里没有回显任何值", 'name="session_token_v2"' in html
          and 'value="sess-' not in html)
    check("号池页显示已坐/可坐与占位", "已坐" in html and "占位" in html)

    html = open_page("/admin/offers")
    check("商品页列出十八项", html.count("/admin/offers/") >= 18,
          f"count={html.count('/admin/offers/')}")

    html = open_page("/admin/egress")
    check("出口页能打开", "出口" in html)

    html = open_page("/admin/announcements")
    check("公告页有写表单", 'name="title"' in html and "存草稿" in html and "发布" in html)
    check("公告页说明了「弹一条」的规则", "只弹最新的一条未读" in html)
    notices(passenger)

    html = open_page("/admin/ops")
    check("待办页能打开", "待办" in html)

    html = open_page("/admin/audit")
    check("审计页能打开", "审计" in html and "保留 30 天" in html)

    html = open_page("/admin/logs")
    check("日志页能打开", "日志" in html and "保留 7 天" in html)
    check("日志页有那一行「不记内容」的说明", "不记内容" in html)

    print()
    failed = [n for n, ok, _ in results if not ok]
    print(f"{len(results) - len(failed)}/{len(results)} 通过"
          + ("" if not failed else f"，失败：{failed}"))


main()
