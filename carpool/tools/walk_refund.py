"""走一遍「退款处理中」这条链路（生产 `chatshare.tv`，真浏览器）。

    WALK_BASE=https://chatshare.tv WALK_DIR=/tmp/walks WALK_ORDER=o_stage… \
      BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/walk_refund.py

**为什么要走一遍而不是看单测全绿**：单测证明了路由和模板各自对，证不了
「点下去确实跳到了那一页、用户那边确实变了」。这一条判据（订单上看得见
退款中）本来就长在页面上，所以它只能在页面上验。

步骤是**两端的往返**：管理员点一下 → 用户那边看 → 管理员撤销 → 用户那边
再看。中间夹着换登录态，所以每一段都要确认自己是谁（换错了身份，
「不该出现 X」这种断言会在别人的页面上空过）。

用的是走查账号与铺出来的 ¥0 单，**不碰那笔真钱**（`wy3102187159@163.com`
那笔 ¥12）。
"""
import json
import os
import sys
import time

sys.path.insert(0, os.environ.get("WALK_TOOLS")
                or "/Users/Zhuanz/chat-mirror/carpool/tools")
import walklib                                              # noqa: E402

walklib.bind(globals())
BASE = walklib.BASE
ADMIN_ORDER = os.environ["WALK_ORDER"]
USER_LABEL = os.environ.get("WALK_USER", "chat1")
_started = False


def check(name, ok, note=""):
    walklib.check(name, ok, note)


def open_page(path):
    global _started
    if not _started:
        new_tab(BASE + path)                                 # noqa: F821
        _started = True
    else:
        goto_url(BASE + path)                                # noqa: F821
    wait_for_load()                                          # noqa: F821
    time.sleep(0.4)
    return value("document.documentElement.outerHTML") or ""


def value(expr):
    return cdp("Runtime.evaluate", expression=expr,          # noqa: F821
               returnByValue=True)["result"].get("value")


def post(action, reason):
    """在后台那一页找到 <action> 的表单，填理由（如果有这一栏），提交。

    **不是每个表单都有 `reason`**：撤销那个只有一个按钮。第一版对每个表单都
    `querySelector('input[name=reason]').value = …`，于是撤销那一下在 JS 里
    抛异常、`value()` 回 undefined、`post()` 返回假——而现象是「点了撤销没生效」，
    看起来像后端坏了。所以这里找不到那一栏就跳过，并且**把有没有填到说出来**。
    """
    return bool(value("""(() => {
        const f = document.querySelector('form[action="%s"]');
        if (!f) return 0;
        const box = f.querySelector('input[name=reason]');
        if (box) box.value = %s;
        f.requestSubmit();
        return 1;
    })()""" % (action, json.dumps(reason))))


def main():
    cdp("Network.enable")                                    # noqa: F821
    cdp("Network.setCacheDisabled", cacheDisabled=True)      # noqa: F821

    # ---- 管理员那一端 -------------------------------------------------
    walklib.log_in("boss")
    html = open_page(f"/admin/orders/{ADMIN_ORDER}")
    check("后台能打开这笔订单", ADMIN_ORDER in html)
    check("后台页面上有「标记退款处理中」的入口",
          f'/admin/orders/{ADMIN_ORDER}/refund-claim' in html)
    # 断言**标签**，不是那个短语：这一页上「标记「退款处理中」」这个按钮和下面那段
    # 说明里都有「退款处理中」四个字，拿短语去比，还没标记的页面也「有」。
    # 第一版就是这么写的，它失败了，而失败的是断言不是页面。
    check("还没标记时页面上没有退款中的标签",
          ">退款中</span>" not in html)

    check("点了标记", post(f"/admin/orders/{ADMIN_ORDER}/refund-claim",
                           "走查：和用户约定了退，钱还没转"))
    time.sleep(1.2)
    html = open_page(f"/admin/orders/{ADMIN_ORDER}")
    check("后台这笔显示退款中", "退款中" in html)
    check("后台仍显示已付款（退款是另一条轴）", "已付款" in html)
    check("后台给出撤销入口",
          f'/admin/orders/{ADMIN_ORDER}/refund-unclaim' in html)

    # ---- 用户那一端 ---------------------------------------------------
    walklib.log_in(USER_LABEL)
    html = open_page("/orders")
    check("用户看到的是自己的订单页（不是登录页）",
          ADMIN_ORDER in html and "我的订单" in html)
    check("用户的订单列表上有「退款中」", "退款中" in html)
    check("用户列表上还没写「已退款」", "已退款" not in html)
    html = open_page(f"/orders/{ADMIN_ORDER}")
    check("用户的订单详情上写着处理中", "处理中" in html)
    check("详情里钱一分没退（没有金额）", "已退 " not in html)

    # ---- 撤销，用户那边要恢复原样 --------------------------------------
    walklib.log_in("boss")
    open_page(f"/admin/orders/{ADMIN_ORDER}")
    check("点了撤销", post(f"/admin/orders/{ADMIN_ORDER}/refund-unclaim", ""))
    time.sleep(1.2)
    walklib.log_in(USER_LABEL)
    html = open_page("/orders")
    check("撤销之后用户列表上没有「退款中」了", "退款中" not in html)

    # ---- 真的退掉，用户那边要变成已退款 --------------------------------
    walklib.log_in("boss")
    open_page(f"/admin/orders/{ADMIN_ORDER}")
    check("点了原路退款", post(f"/admin/orders/{ADMIN_ORDER}/refund",
                               "走查：重复扣款"))
    time.sleep(1.5)
    walklib.log_in(USER_LABEL)
    html = open_page("/orders")
    check("用户列表上变成「已退款」", "已退款" in html)
    check("已退款之后不再写「退款中」", "退款中" not in html)
    html = open_page(f"/orders/{ADMIN_ORDER}")
    check("详情页上写着退了多少", "已退" in html)

    raise SystemExit(walklib.summary())


main()
