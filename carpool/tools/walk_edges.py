"""判据 3 里那几条边角：三个宽度、上传、生图。

    BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/walk_edges.py

为什么单独一份：它们和「进得去 / 发得出」不是同一条路径——宽度是**排版**，
上传走的是镜像转发的 multipart，生图要等上游出图。前两条路子错了都不会
报错，只会让人在某个宽度上看到横向滚动、或者在附件的转圈里等到超时。

判定写在输出里（`check`），但**原始的观测量也打出来**：宽度打的是
`scrollWidth - innerWidth`（横向溢出几个像素），上传打的是有没有出现错误条，
生图打的是回复里有没有 `<img>`。

三个宽度：1440（桌面）、390（iPhone 常见的 CSS 宽度）、320（最窄的那一档，
也是最容易挤坏的一档）。
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import walklib                                                    # noqa: E402
from walklib import check, enter_chat, log_in, summary, value      # noqa: E402

walklib.bind(globals())

WIDTHS = (1440, 390, 320)
PAGES = ("/dashboard", "/", "/orders", "/usage", "/announcements", "/status")
LABEL = os.environ.get("WALK_LABEL", "mix1")

# 上传的那张图由 `walklib.png_fixture` 当场拼出来并**自查**（自检的理由见那里：
# 这块数据静静地坏过两次，而两次的现象都是「上传成功、模型看不见」）。
# 走的是镜像转发的 multipart，所以空文件或伪造的字节到不了那一步。
UPLOAD = "/tmp/walk-upload.png"


def resize(width: int) -> None:
    """按 CSS 像素设视口。`deviceScaleFactor=1` 是为了让 scrollWidth 直接可比。"""
    cdp("Emulation.setDeviceMetricsOverride", width=width, height=900,
        deviceScaleFactor=1, mobile=width < 500)


def clear_resize() -> None:
    cdp("Emulation.clearDeviceMetricsOverride")


def overflow() -> tuple[int, int]:
    got = value("""JSON.stringify({
        scroll: document.documentElement.scrollWidth,
        inner: window.innerWidth})""")
    try:
        data = json.loads(got or "{}")
    except ValueError:
        return (0, 0)
    return int(data.get("scroll", 0)), int(data.get("inner", 0))


def widths() -> None:
    for width in WIDTHS:
        resize(width)
        for path in PAGES:
            walklib.goto(path)
            walklib.settle(1.0)
            scroll, inner = overflow()
            check(f"{width}px {path} 不横向溢出", scroll <= inner + 1,
                  f"scrollWidth {scroll} / innerWidth {inner}（多 {scroll - inner}px）")
        clear_resize()
        # 视口换回去之后再走一遍，确认没有把尺寸留在覆盖状态上。
        walklib.goto("/dashboard")


def upload() -> None:
    """上传一张图：能不能选中、能不能传完、能不能发出去、模型看没看见。"""
    took = enter_chat()
    if took <= 0:
        check("上传前能进聊天", False, "进不去")
        return
    walklib.png_fixture(UPLOAD)
    # **按真实路径挂**（点 ＋ → 从电脑上传 → 选文件框），不是往 input 里塞：
    # 客户端的上传编排从菜单那一项开始，塞 input 只会让缩略图出现而永远不上传
    # （见 `walklib.attach` 的说明，2026-10-16 一整轮走查卡在这儿）。
    ok = walklib.attach(UPLOAD)
    check("按真实路径挂上了文件", ok, "点 ＋ → 从电脑上传 → 喂给选文件框")
    if not ok:
        return
    # 缩略图是**本地**读出来的，那时上传还在跑。发早了，上游收到的是「一句话 +
    # 一个还没传完的附件」，它会回「未看到图片」——而那不是上传坏了，是我们比它先动手。
    arrived = walklib.wait_for("!!document.querySelector('main img, form img')", 20)
    check("附件出现在输入框里", arrived is not None,
          f"{arrived:.1f}s" if arrived is not None else "20 秒没出现")
    walklib.settle(10.0)
    first = walklib.send("这张图是什么颜色？只回一个词。", seconds=90)
    check("带图的消息发得出去", first > 0, f"首字 {first:.1f}s" if first > 0 else "没有回复")
    body = walklib.text()
    check("上传没有报错", "上传失败" not in body and "failed to upload" not in body.lower())
    check("附件没有被拒（没有「不支持」）", "不支持" not in body)
    # **要的是模型真的看见了。** 图是纯红 (220,20,20)，所以回复里应当出现「红」。
    # 少了这一条，「发得出去」就只是一个关于我们自己的断言：图没到上游也照样通过。
    reply = walklib.wait_for_reply(seconds=60)
    check("模型看见的是红色", "红" in reply, f"它回的是「{reply[:40]}」")


def image_gen() -> None:
    """让它画一张图，看回复里有没有图。"""
    if not walklib.composer_found():
        check("生图前在聊天页", False, "不在聊天页")
        return
    before = int(value("document.querySelectorAll('" + walklib.REPLY_IMG
                               + "').length") or 0)
    first = walklib.send("画一只很小的蓝色圆形，不要别的。", seconds=180)
    check("生图那条发得出去", first > 0, f"{first:.1f}s" if first > 0 else "没有发出去")
    # 生图比文字慢：节点先出现（占位），图再出来。所以这里等的是**图**，
    # 而且给它足够长的时间——上游画一张图几十秒是常态。
    arrived = walklib.wait_for(
        f"document.querySelectorAll('{walklib.REPLY_IMG}').length > {int(before)}",
        seconds=180)
    got = int(value(f"document.querySelectorAll('{walklib.REPLY_IMG}').length") or 0)
    check("回复里出现了图片", arrived is not None,
          f"{before} -> {got} 张" + (f"，等了 {arrived:.1f}s" if arrived else "，180 秒没出来"))
    walklib.settle(3.0)


log_in(LABEL)
if os.environ.get("WALK_SKIP_WIDTHS") != "1":
    widths()
upload()
image_gen()
raise SystemExit(summary())
