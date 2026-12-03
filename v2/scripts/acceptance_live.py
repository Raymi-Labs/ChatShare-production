"""对**线上**做一次完整的用户旅程验收。跑在业务机上，打真实域名。

不是单元测试：走的是真实 HTTPS、真实 nginx、真实库。这条路径就是用户会走的路径。

    注册 → 验证邮箱 → 登录 → 进聊天域 → 复验那次泄漏

最后一步是方案里的「上线门」：2026-09-30 那次泄漏是 `/codex` 返回了上游账号
**可用的登录凭据**（非空 accessToken / sessionToken）。这里用一个真实登录的普通用户
去访问它，必须 404，且响应体里不能出现任何令牌、邮箱、上游编号。

验证邮箱要读一次性令牌——信是发到 163 邮箱的，这里从库里取（令牌本身就是随机的，
取出来用和点邮件里的链接是同一件事）。

跑完把这个测试账号标成 banned：不删（业务账本是永久的），但标清楚它不是真人。
"""
from __future__ import annotations

import http.cookiejar
import json
import pathlib
import shlex
import subprocess
import re
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SITE = "https://chatshare.tv"
CHAT = "https://plus.chatshare.tv"
# 目标库。本地存在就直接读；否则认为它是一台服务器上的路径，走 ssh 去读。
DB = sys.argv[1] if len(sys.argv) > 1 else "/data/chatshare.db"
HOST = sys.argv[2] if len(sys.argv) > 2 else "198.12.92.210"

# 证书是 Let's Encrypt 签的，但我们打的是本机 IP + Host 头，所以要跳过校验。
# **只在这个验收脚本里这么做**，应用本身照常校验证书。
INSECURE = ssl.create_default_context()
INSECURE.check_hostname = False
INSECURE.verify_mode = ssl.CERT_NONE

FAILURES: list[str] = []


def step(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'✓' if ok else '✗'} {label}" + (f"   —— {detail}" if detail else ""))
    if not ok:
        FAILURES.append(label)


def make_opener(follow: bool):
    jar = http.cookiejar.CookieJar()
    handlers = [urllib.request.HTTPCookieProcessor(jar),
                urllib.request.HTTPSHandler(context=INSECURE)]
    if not follow:
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **kw):
                return None
        handlers.append(_NoRedirect())
    return urllib.request.build_opener(*handlers), jar


def call(opener, url, *, data=None, method=None, headers=None):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    # 每个请求一条新连接。urllib 默认复用连接，而服务端在 404 之后会关掉它——
    # 复用一条已经关了的连接会报 `SSL: UNEXPECTED_EOF_WHILE_READING`，
    # 看起来像服务坏了，其实是客户端复用了死连接（浏览器会自己重试，
    # 这个脚本不会）。这是测试脚本的问题，不是服务的问题。
    req.add_header("Connection", "close")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    # 头名统一小写：`dict(headers)` 是大小写敏感的，而 Starlette 发的是
    # `location` —— 用 `.get("Location")` 会永远取不到，静默当成「没有跳转」。
    try:
        response = opener.open(req, timeout=25)
        return response.status, _lower(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, _lower(exc.headers), exc.read()


def _lower(headers) -> dict:
    return {k.lower(): v for k, v in headers.items()}


def _run_sql(sql: str, args: tuple) -> list[tuple]:
    """在库上跑一句 SQL。库在本机就直接连，在服务器上就走 ssh。

    **验收要在真实公网路径上跑**：从服务器内部打 `chatshare.tv` 会落到本机 nginx
    的默认 server block（那一个是聊天域），而真实用户走的是转发层那条路
    （64.83.9.190 → 198.12.92.210:60403）。所以 HTTP 这一段在本地跑，
    只有读令牌/改状态这一两句绕到服务器上。
    """
    if pathlib.Path(DB).exists():
        conn = sqlite3.connect(DB, timeout=15)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    code = ("import sqlite3,json,sys;"
            "c=sqlite3.connect(sys.argv[1]);"
            "c.execute(sys.argv[2],json.loads(sys.argv[3]));c.commit();"
            "print('ok')")
    remote = (
        f"docker run --rm -v $(dirname {DB}):/d -w /d chatshare-v2:local "
        f"python -c {shlex.quote(code)} /d/$(basename {DB}) "
        f"{shlex.quote(sql)} {shlex.quote(json.dumps(list(args)))}")
    done = subprocess.run(
        ["ssh", "-i", str(pathlib.Path.home() / ".ssh" / "chatshare_deploy"),
         "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", f"root@{HOST}", remote],
        capture_output=True, text=True, timeout=90)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip()[:300])
    return []


def verify_token(email: str) -> str | None:
    """取这个账号最近一条未用过的验证令牌。

    信发到 163 邮箱，这里从库里取——令牌本身就是随机的，
    取出来用和用户点邮件里的链接是同一件事。
    """
    if not pathlib.Path(DB).exists():
        code = ("import sqlite3,json,sys;"
                "c=sqlite3.connect(sys.argv[1]);"
                "print(json.dumps(c.execute(sys.argv[2],json.loads(sys.argv[3])).fetchall()))")
        remote = (
            f"docker run --rm -v $(dirname {DB}):/d -w /d chatshare-v2:local "
            f"python -c {shlex.quote(code)} /d/$(basename {DB}) "
            f"{shlex.quote(SQL_TOKEN)} {shlex.quote(json.dumps([email]))}")
        done = subprocess.run(
            ["ssh", "-i", str(pathlib.Path.home() / ".ssh" / "chatshare_deploy"),
             "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", f"root@{HOST}", remote],
            capture_output=True, text=True, timeout=90)
        if done.returncode != 0:
            raise RuntimeError(done.stderr.strip()[:300])
        rows = json.loads(done.stdout.strip())
        return rows[0][0] if rows else None

    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(SQL_TOKEN, (email,)).fetchone()
        return row["token"] if row else None
    finally:
        conn.close()


SQL_TOKEN = (
    "SELECT t.token FROM email_tokens t JOIN users u ON u.user_id = t.user_id"
    " WHERE u.email=? AND t.kind='verify' AND t.used_at IS NULL"
    " ORDER BY t.expires_at DESC LIMIT 1")


def main() -> int:
    stamp = str(int(time.time()))
    email = f"acceptance-{stamp}@example.com"
    password = "acceptance-check-2026"

    print("=" * 76)
    print(f"线上验收   {SITE}")
    print(f"测试账号   {email}")
    print("=" * 76)

    # ---- 1. 匿名可见的页面 ----
    opener, _ = make_opener(follow=True)
    status, _, _ = call(opener, SITE + "/")
    step("落地页匿名可访问", status == 200, str(status))

    status, _, store = call(opener, SITE + "/store")
    prices = sorted({int(x) for x in re.findall(rb"\xc2\xa5(\d+)", store)})
    step("商店页有真实价格", status == 200 and len(prices) >= 3,
         f"{[f'¥{p}' for p in prices[:5]]}")

    # ---- 2. 注册 ----
    status, _, _ = call(opener, SITE + "/register",
                        data={"email": email, "password": password})
    step("注册提交成功", status in (200, 303), str(status))

    # ---- 3. 验证邮箱 ----
    token = verify_token(email)
    step("库里查得到验证令牌", token is not None)
    if token is None:
        return _report()

    status, _, _ = call(opener, SITE + f"/verify?token={urllib.parse.quote(token)}")
    step("验证邮箱", status in (200, 303), str(status))

    # ---- 4. 登录 ----
    opener, jar = make_opener(follow=False)
    status, headers, _ = call(opener, SITE + "/login",
                              data={"email": email, "password": password})
    step("登录成功并下发会话", status in (200, 303), str(status))

    # ---- 5. 进聊天域（一次性票据）----
    status, headers, _ = call(opener, SITE + "/chat/enter")
    location = headers.get("location", "")
    step("拿到进入票据并跳向聊天域", status == 303 and location.startswith(CHAT),
         location[:70] if location else f"{status}")

    if not location.startswith(CHAT):
        return _report()

    status, headers, _ = call(opener, location)
    landed = headers.get("location", "")
    step("票据在聊天域换出登录态", status == 303, f"{status} → {landed}")
    chat_cookies = jar

    # ---- 6. 聊天域：真的能读到一个官方页面 ----
    status, _, page = call(opener, CHAT + "/")
    step("聊天页可用", status == 200, str(status))
    step("页面里注入了我们的脚本", b"data-chatshare-inject" in page)
    step("页面里没有上游账号的身份", b"@gmail.com" not in page and b"@qq.com" not in page)

    # ---- 6b. 登录态是真的（不是匿名壳） ----
    #
    # **这一条是 2026-09-30 那天最贵的教训。** 上游在「一部分请求」上回的是
    # Cloudflare 挑战页（8.9KB，带 cf-mitigated: challenge），前端在里面找不到会话，
    # 就渲染成**匿名态**：页面看着还在、能输入，发消息毫无反应。
    # 只断言「HTTP 200」是抓不住它的——它确实 200。
    import re as _re
    import json as _json
    boot = _re.search(rb'id="client-bootstrap"[^>]*>(.*?)</script>', page, _re.DOTALL)
    session = {}
    if boot:
        try:
            session = (_json.loads(boot.group(1)).get("session") or {})
        except ValueError:
            session = {}
    step("聊天页是登录态（启动数据里有会话）", bool(session.get("user")))
    step("聊天页不是 Cloudflare 挑战页",
         b"cf-mitigated" not in page and len(page) > 50_000,
         f"{len(page)} 字节")

    # ---- 6c. sentinel：发消息的第一枪 ----
    #
    # 官方前端发消息前必须先拿这个令牌。名单里写着「服务端算 sentinel」，
    # 但曾经没有任何东西实现它 → 404 → **一条消息都发不出去**。
    status, _, sentinel = call(opener, CHAT + "/backend-api/sentinel/chat-requirements",
                               data={"p": "acceptance"}, method="POST")
    token = ""
    try:
        token = str(_json.loads(sentinel).get("token") or "")
    except ValueError:
        token = ""
    step("拿得到 sentinel 令牌", status == 200 and bool(token), f"HTTP {status}")

    # ---- 7. 上线门：复验那次泄漏 ----
    print()
    print("  上线门：复验 2026-09-30 那次泄漏")
    status, _, leaked = call(opener, CHAT + "/codex")
    step("/codex 被拒绝", status == 404, f"HTTP {status}")
    step("/codex 响应体为空", len(leaked) == 0, f"{len(leaked)} 字节")

    text = leaked.decode("utf-8", "replace")
    step("响应体里没有 accessToken",
         not re.search(r'"accessToken"\s*:\s*"[^"]+"', text))
    step("响应体里没有 sessionToken",
         not re.search(r'"sessionToken"\s*:\s*"[^"]+"', text))
    step("响应体里没有邮箱", not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text))

    for path in ("/settings", "/settings/security", "/pricing", "/backend-api/payments/x",
                 "/backend-api/checkout_pricing_config/configs/US"):
        status, _, body = call(opener, CHAT + path)
        step(f"{path} 不开放", status in (403, 404) and len(body) < 200, f"HTTP {status}")

    _mark_test_account(email)
    return _report()


def _mark_test_account(email: str) -> None:
    """把这个验收账号标成 banned：不删（账本永久），但标清楚它不是真人。"""
    _run_sql("UPDATE users SET status='banned' WHERE email=?", (email,))
    print()
    print(f"  测试账号 {email} 已标为 banned（不删，账本永久）")


def _report() -> int:
    print()
    print("=" * 76)
    if FAILURES:
        print(f"结论：不通过（{len(FAILURES)} 项失败）")
        for item in FAILURES:
            print(f"  ✗ {item}")
    else:
        print("结论：全部通过")
    print("=" * 76)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
