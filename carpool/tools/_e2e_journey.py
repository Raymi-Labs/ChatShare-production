"""快档 E2E 的三条 journey：`site` / `chat` / `order`。

由 `run_e2e.py` 用 browser-use 执行，不单独跑：

    E2E_SCENARIO=chat E2E_SID_FILE=... browser-use < tools/_e2e_journey.py

三条都在**起终点断言**、中间只记轨迹（见 `docs/E2E.md`）：
起点没进去 = 前置状态/部署坏了；终点不对 = 被测功能坏了；中间偏了看轨迹。
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import time

TOOLS = os.environ.get("E2E_TOOLS") or "/Users/Zhuanz/chat-mirror/carpool/tools"
sys.path.insert(0, TOOLS)

import fastlib                                                 # noqa: E402
import walklib                                                 # noqa: E402

fastlib.bind(globals())
walklib.bind(globals())

SCENARIO = os.environ.get("E2E_SCENARIO", "")
SEAT = os.environ.get("E2E_SEAT", "")
PROMPT = "Reply with exactly one word: pong"

ENTER = 'form[action="/chat/enter"] button'


def _fail(message: str) -> None:
    raise AssertionError(message)


def _sid() -> str:
    path = os.environ.get("E2E_SID_FILE", "")
    if not path:
        _fail("E2E_SID_FILE 没给")
    return pathlib.Path(path).read_text(encoding="utf-8").strip()


# ---------------------------------------------------------------- site


def site(trace, sid: str) -> dict:
    """匿名首页 → 会话登录 → 概览 → 账户 → 退出 → 概览被挡回登录页。"""
    fastlib.drop_session()
    fastlib.open_page("/")
    if not fastlib.value('!!document.querySelector(\'a[href="/login"]\')'):
        _fail("匿名首页没有登录入口")
    trace.step("匿名首页")

    fastlib.use_session(sid)
    fastlib.open_page("/dashboard")
    if fastlib.wait_until(f'!!document.querySelector(\'{ENTER}\')', 20) is None:
        _fail("概览没有「进入聊天」——会话可能无效，或票没铺上")
    trace.step("概览带票")

    fastlib.open_page("/account")
    if fastlib.wait_text("账户", 15) is None:
        _fail("账户设置页没打开")
    trace.step("账户设置")

    try:
        fastlib.submit_form('form[action="/logout"]')
    except Exception:                                          # noqa: BLE001
        pass                                    # 提交那一瞬文档在换，求值会失败
    if fastlib.wait_until(
            'location.pathname === "/" && !!document.querySelector(\'a[href="/login"]\')',
            20) is None:
        _fail("退出后没有回到匿名首页")
    trace.step("退出登录")

    fastlib.open_page("/dashboard")
    if fastlib.wait_path("/login", 20) is None:
        _fail("退出后仍能打开概览")
    trace.step("概览被挡回登录页")
    return {}


# ---------------------------------------------------------------- chat


def chat(trace, sid: str) -> dict:
    """进入聊天 → 发固定 prompt → 断言回复里有 pong、URL 变成 /c/<id>。"""
    fastlib.use_session(sid)
    fastlib.open_page("/dashboard")
    if fastlib.wait_until(f'!!document.querySelector(\'{ENTER}\')', 20) is None:
        _fail("概览没有「进入聊天」——会话可能无效，或票没铺上")
    trace.step("概览带票")

    started = time.monotonic()
    try:
        fastlib.submit_form('form[action="/chat/enter"]')
    except Exception:                                          # noqa: BLE001
        pass
    waited = None
    beat = fastlib.Heartbeat("等输入框")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        beat.tick()
        if fastlib.challenge_page():
            _fail("聊天页是 Cloudflare 挑战页（可能来自入站边缘，也可能是上游账号被挑战）；jump 模式仍然出现就说明是账号侧，不是边缘")
        if fastlib.anonymous_page():
            _fail("聊天页是匿名版（账号软限流）——发送必失败，别等了")
        if fastlib.composer_real():
            waited = time.monotonic() - started
            break
        time.sleep(0.25)
    if waited is None:
        _fail("进入聊天后没有可输入的输入框——看轨迹里的 URL 和 console.txt")
    trace.step(f"可输入 (+{time.monotonic() - started:.1f}s)")

    # 先问服务端「这个座位真的进来了吗」。镜像重建会让已签发的票据失效，
    # 而页面那时长得和「未登录」一模一样——不先验这一下，就会对着匿名会话
    # 发消息、等 60 秒，再报一个看不出原因的失败。
    status = fastlib.account_status()
    if status != 200:
        _fail(f"座位票据没有生效（/backend-api/me 返回 {status}）——"
              "多半是镜像刚重启过，重新进一次即可")
    if fastlib.anonymous_page():
        _fail("聊天页是匿名版（账号软限流）：页面拿不到 JS 模块，发送必失败")
    trace.step("席位生效")

    # **同一会话连发三条。** 只发一条证明不了「第二条消息」——那正是历史上
    # 被上游 403 的那一类问题。每条都要有对应的回复，且会话 id 不变。
    turns = int(os.environ.get("E2E_CHAT_TURNS") or 3)
    words = ["pong", "two", "three"][:max(1, turns)]
    conversation = ""
    last_reply = ""
    sent_first = 0.0
    for index, word in enumerate(words, 1):
        sent = fastlib.send_prompt(f"Reply with exactly one word: {word}", 30)
        if sent < 0:
            bad = [line for line in fastlib.failed_requests()
                   if "/conversation" in line]
            hint = ("；上游拒绝 " + bad[0]) if bad else ""
            _fail(f"第 {index} 条发送后没有出现助手消息节点" + hint)
        if index == 1:
            sent_first = sent
        trace.step(f"已发送第 {index} 条 (+{sent:.1f}s)")

        # 不用 walklib.wait_for_reply：它只等文字，发送被拒时页面已经冒出错误
        # 气泡了，它还会等满 60 秒。fastlib 版本会盯失败信号并立即中止。
        reply = fastlib.wait_reply(60)
        trace.step(f"收到第 {index} 条回复")
        if reply.strip() != word:
            _fail(f"第 {index} 条回复不精确等于 {word}：{reply.strip()[:120]!r}")
        current = walklib.conversation_id()
        if index == 1:
            conversation = current
            if "/c/" not in fastlib.path():
                _fail("回复后 URL 不是 /c/<id>：" + fastlib.path())
        elif current != conversation:
            _fail(f"第 {index} 条跑到了另一个会话：{current[:40]}")
        last_reply = reply
    return {"reply": last_reply.strip()[:80], "conversation": conversation,
            "enter_s": round(waited, 1), "send_s": round(sent_first, 1),
            "turns": len(words)}


# ---------------------------------------------------------------- order


def order(trace, sid: str) -> dict:
    """商品页 → 下单 → 付款页出现支付入口。**不点付款。**
    返回 order_id，编排器在 journey 结束后立即关单（不占座）。
    """
    fastlib.use_session(sid)
    fastlib.open_page("/store")
    if fastlib.wait_until('!!document.querySelector(\'form[action="/order"]\')',
                          20) is None:
        _fail("商品页没有下单表单")
    trace.step("商品页")

    picked = fastlib.value("""(() => {
        const forms = [...document.querySelectorAll('form[action="/order"]')];
        const form = forms.find(f => f.querySelector(
            'input[name=offer_id][value="plus-3-30d"]')) || forms[0];
        if (!form) return "";
        const offer = form.querySelector('input[name=offer_id]').value;
        form.requestSubmit();
        return offer;
    })()""")
    if not picked:
        _fail("没有可下单的 offer")
    trace.step(f"下单 {picked}")

    if fastlib.wait_path("/pay/", 30) is None:
        _fail("下单后没有进付款页（可能被限流/售罄/未验证）")
    order_id = fastlib.path().split("/pay/")[1].split("/")[0]
    trace.step("付款页")

    entry = fastlib.wait_until('!!document.querySelector(\'form[action$="/go"]\')', 10)
    mock = False
    if entry is None:
        mock = bool(fastlib.value(
            f'!!document.querySelector(\'form[action="/pay/{order_id}"]\')'))
    if entry is None and not mock:
        _fail("付款页没有支付入口（真实渠道未配好，mock 也没开）")
    trace.step("支付入口 " + ("mock" if mock else "real"))
    return {"order_id": order_id, "channel": "mock" if mock else "real"}


# ---------------------------------------------------------------- 入口


def main() -> int:
    trace = fastlib.Trace(SCENARIO, SEAT)
    fastlib.watch_errors()
    run = {"site": site, "chat": chat, "order": order}.get(SCENARIO)
    if run is None:
        print(f"未知场景 {SCENARIO!r}")
        return 2
    try:
        extra = run(trace, _sid()) or {}
        payload = trace.done(True, json.dumps(extra, ensure_ascii=False))
        payload.update(extra)
        fastlib.emit(payload)
        return 0
    except BaseException as exc:                      # noqa: BLE001
        where = trace.fail(exc)
        print(f"FAIL {SCENARIO}: {exc}", flush=True)
        print(f"trace: {where}", flush=True)
        fastlib.emit({"scenario": SCENARIO, "ok": False,
                      "error": str(exc)[:300], "dir": str(where)})
        return 1


raise SystemExit(main())
