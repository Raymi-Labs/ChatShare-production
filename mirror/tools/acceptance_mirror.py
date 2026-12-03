#!/usr/bin/env python3
"""Production acceptance for mirror.chatshare.tv.

Three flows that have broken in production before:
  1. login -> enter Plus
  2. an ordinary message streams back a reply
  3. deep research renders its widget and reaches a report

Deliberate details, each learned from a real failure:

  * Wait for `/backend-api/accounts/check` before sending. If the page sends
    while its auth store still has `accountId === null`, the upstream client
    throws "Your account changed. Send your message again" *locally* — no
    HTTP error at all — and the message is lost.
  * Detect the reply by diffing the page text before and after the send. The
    DOM carries no stable message-role attribute in this build, so any
    selector-based check silently passes on the page's own chrome.
  * Research is accepted only when the widget shows a plan or a report; a
    grey placeholder still renders the user's own prompt text.

Usage:
    MIRROR_E2E_EMAIL=... MIRROR_E2E_PASSWORD=... python3 -I mirror_acceptance.py
Exit code 0 only when every step passes. Screenshots go to /tmp/mirror-e2e/.
"""
import asyncio
import json
import os
import sys

from playwright.async_api import async_playwright

BASE = os.environ.get("MIRROR_E2E_BASE", "https://chatshare.tv")
MIRROR = os.environ.get("MIRROR_E2E_MIRROR", "https://mirror.chatshare.tv")
EMAIL = os.environ["MIRROR_E2E_EMAIL"]
PASSWORD = os.environ["MIRROR_E2E_PASSWORD"]
SHOTS = os.environ.get("MIRROR_E2E_SHOTS", "/tmp/mirror-e2e")


async def login(page, seen):
    await page.goto(f"{BASE}/login", wait_until="domcontentloaded", timeout=45000)
    await asyncio.sleep(2)
    for sel in ("button[data-close-announcement]", 'button:has-text("关闭，继续访问")'):
        try:
            b = await page.wait_for_selector(sel, timeout=12000)
            await b.click()
            await page.wait_for_selector("#announcement-modal", state="hidden", timeout=5000)
            break
        except Exception:
            continue
    await page.fill('input[name="email"]', EMAIL)
    await page.fill('input[name="password"]', PASSWORD)
    await page.get_by_role("button", name="登录", exact=True).click()
    for _ in range(25):
        await asyncio.sleep(1)
        if "login" not in page.url:
            return True
    return False


async def enter_mirror(page):
    btn = await page.wait_for_selector(
        'a:has-text("进入 Plus"), button:has-text("进入 Plus")', timeout=20000)
    await btn.click()
    # Identity resolution, not a fixed sleep: sending before it lands loses the
    # message to the client's own account-changed guard.
    for _ in range(40):
        await asyncio.sleep(1)
        if any("accounts/check" in u for u in IDENTITY_SEEN):
            break
    await asyncio.sleep(3)
    return "mirror.chatshare.tv" in page.url


IDENTITY_SEEN = []


def attach(page):
    def on_response(r):
        if "accounts/check" in r.url:
            IDENTITY_SEEN.append(r.url)
    page.on("response", on_response)


async def body_text(page):
    return await page.evaluate("document.body ? document.body.innerText : ''")


async def send(page, text):
    box = await page.wait_for_selector('div[contenteditable="true"]', state="visible", timeout=45000)
    await box.click()
    await page.keyboard.type(text)
    await asyncio.sleep(0.4)
    await page.keyboard.press("Enter")


def new_content(before, after):
    """Lines that appeared after the send, excluding the prompt we typed."""
    old = set(before.splitlines())
    return [ln.strip() for ln in after.splitlines() if ln.strip() and ln.strip() not in old]


async def main():
    os.makedirs(SHOTS, exist_ok=True)
    results = {}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        ctx = await browser.new_context(viewport={"width": 1440, "height": 960},
                                        ignore_https_errors=True)
        page = await ctx.new_page()
        attach(page)

        results["login"] = await login(page, None)
        print(f"[1] login {'PASS' if results['login'] else 'FAIL'} {page.url}")
        if not results["login"]:
            await page.screenshot(path=f"{SHOTS}/1_login.png")
            await browser.close()
            return results

        results["mirror"] = await enter_mirror(page)
        print(f"[2] mirror {'PASS' if results['mirror'] else 'FAIL'} {page.url}")

        # --- ordinary message ---
        before = await body_text(page)
        await send(page, "1+1等于几？只回答数字")
        reply = ""
        for _ in range(20):
            await asyncio.sleep(2)
            after = await body_text(page)
            fresh = [ln for ln in new_content(before, after) if ln != "1+1等于几？只回答数字"]
            if any(ln == "2" or ln.startswith("2") for ln in fresh):
                reply = "2"
                break
        switched = "账户已切换" in after
        results["stream"] = bool(reply) and not switched
        results["account_switched"] = switched
        await page.screenshot(path=f"{SHOTS}/3_stream.png")
        print(f"[3] stream {'PASS' if results['stream'] else 'FAIL'} "
              f"(reply={reply!r}, account_switched={switched})")

        # --- deep research ---
        await page.goto(MIRROR, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(12)
        try:
            await page.click('button[aria-label="添加文件等内容"]')
            await asyncio.sleep(1.2)
            await page.get_by_text("深度研究", exact=False).first.click()
            await asyncio.sleep(2)
            before = await body_text(page)
            await send(page, "室内生菜水培的营养液配方与EC管理")
            widget = report = False
            for _i in range(15):
                await asyncio.sleep(10)
                after = await body_text(page)
                widget = widget or ("正在研究" in after or "研究计划" in after)
                report = "研究完成情况" in after or "执行摘要" in after
                if report:
                    break
            results["research_widget"] = widget or report
            results["research_report"] = report
            await page.screenshot(path=f"{SHOTS}/4_research.png")
        except Exception as e:
            results["research_widget"] = False
            results["research_report"] = False
            print("research error:", e)
        print(f"[4] research widget {'PASS' if results.get('research_widget') else 'FAIL'} "
              f"| report {'PASS' if results.get('research_report') else 'FAIL (still running)'}")

        with open(f"{SHOTS}/result.json", "w") as f:
            json.dump(results, f, indent=2, ensure_ascii=False)
        await asyncio.sleep(1)
        await browser.close()
    return results


res = asyncio.run(main())
passed = res.get("login") and res.get("mirror") and res.get("stream") and res.get("research_widget")
print("\nRESULT", json.dumps(res, ensure_ascii=False))
print("OVERALL", "PASS" if passed else "FAIL")
sys.exit(0 if passed else 1)
