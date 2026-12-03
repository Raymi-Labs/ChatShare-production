"""号池体检：**哪些号今天真的能进聊天。**

    sudo PYTHONPATH=/opt/carpool /usr/bin/python3 -m carpool.fleet_health \\
        --db /opt/carpool/state/carpool.db

**在宿主上跑，不在容器里。** 两个理由，都是踩出来的：

* 容器里没有 `curl`，而 Python 的 `urllib` **不支持 SOCKS**——第一版探活拿
  urllib 走 `socks5h://`，于是 21 个号报「unreachable」。那是探活的毛病。
* 出口是号的一部分（见 `import_egress`），而凭据只能写进 0600 的临时文件、
  不进 argv：`ps` 看得见命令行，而出口 URL 里带着代理口令。

## 判据：**取一次聊天页，看里面有没有会话数据**

不是「`/api/auth/session` 有没有令牌」。这句话是三次判错之后才写下来的：

* 第一版问 `/backend-api/me` 并带上存下来的 bearer → 25 个号里 24 个报「活」，
  而真机走进聊天是登录页（bearer 和 cookie 是两套东西）；
* 第二版问会话端点能不能换出令牌 → 24 个报「能换出来」，可那个令牌的 `exp`
  是几天前（镜像不带它出网），**仍然**是登录页；
* 第三版按「正文里有没有 `logged-out`」判 → 两个变体的 JS 里都有这个字符串，
  于是匿名页被判成登录态。**判错的代价是一整轮排查的方向**。

能分辨的只有一样：**文档里有没有账号自己的东西**（`"email"` / `"planType"` /
`"id":"user-`）。有 → 这个号能把乘客的账号渲染出来；没有 → 乘客看到的是一个
能用、但走上游匿名档的输入框：没有历史、没有账号、同车隔离形同虚设。

2026-10-15 实测的形状，两种号泾渭分明：

    自采的 Pro（浏览器收的）      676,211 字  email/planType/user 都在  → 能用
    自采的 Plus（10-14 收的）     675,758 字  都在                      → 能用
    V2 搬过来的（24 个）          602,993 字  一个都没有                → 匿名页

所以那份凭据能打 API、能开发送，却渲染不出登录态的页面——**这不是镜像的毛病，
是凭据的来源不够**：要的是「浏览器真的登进去过」的那一份，不是一份 cookie 快照。

结论分四种：

  * **alive** —— 页面带账号数据。这个号现在真的能服务乘客。
  * **api-only** —— 会话端点答得出令牌，但页面是匿名的。**不能卖**：乘客付了钱
    看到的是「能用但没有自己的东西」的聊天。
  * **dead** —— 上游回未登录的包。
  * **unreachable** —— 出口或网络的事，不是号的事。

**只读**（`--pause-dead` 除外，那是人明确要求的动作）；不打印任何凭据值。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .config import settings
from .db import Db

PAGE_URL = "https://chatgpt.com/"
SESSION_URL = "https://chatgpt.com/api/auth/session"
SESSION_COOKIE = "__Secure-next-auth.session-token"
TIMEOUT = 30
CURL = "/usr/bin/curl"


@dataclass(frozen=True)
class Probe:
    account_id: str
    tier: str
    purpose: str
    status: str
    # 凭据行的写入时间。**它不是会话的年龄**：导入的凭据是今天写的、会话是老早的，
    # 所以只以探活结论为准。
    written_days: int
    egress: str
    verdict: str
    note: str

    @property
    def usable(self) -> bool:
        """**能不能卖、能不能用**只有一条：页面渲染得出乘客的账号。

        `api-only` 不算——它能开发送（走上游的匿名档），所以本地一切检查都过得去，
        而乘客看到的是一个没有历史的 ChatGPT。
        """
        return self.verdict == "alive"


def _session_cookies(secret: str) -> dict[str, str]:
    """把存下来的会话令牌摊成上游认的那几个 cookie。

    存的形状是 `sess-<块0>|||<块1>`（收割那个脚本写的），因为 NextAuth 把大于
    4KB 的 JWE **拆到 `.0` / `.1` 两个 cookie 名**下。整段塞进裸名字里，
    上游读不了——而症状是**返回一个未登录的包**，不是报错。

    踩过一次：探活第一版就是这么发的，于是 23 个号报「死」，死的只是探活自己。
    镜像那边同一段逻辑在 `mirror/config.py` 的 `session_cookies`；两边分开部署，
    所以这份是**故意重复**的。
    """
    if secret.startswith("sess-"):
        secret = secret[len("sess-"):]
    pieces = [piece for piece in secret.split("|||") if piece]
    if not pieces:
        return {}
    if len(pieces) == 1:
        return {SESSION_COOKIE: pieces[0]}
    return {f"{SESSION_COOKIE}.{index}": piece for index, piece in enumerate(pieces)}


def _curl_config(found: dict, url: str = SESSION_URL) -> str:
    """这次请求的 curl 配置。**凭据只在这里出现**：写成文件（0600）、不进 argv。

    不带 bearer 是有意的，也是这个号能不能用的关键：上游会给一部分号发一个
    已经过期的 accessToken，带上它反而 401；只带 cookie 是 200。
    """
    cookies = {k: v for k, v in (found.get("jar") or {}).items() if v}
    cookies.update(_session_cookies(str(found.get("session_token_v2") or "")))
    lines = [
        f'url = "{url}"',
        "silent",
        "show-error",
        f"max-time = {TIMEOUT}",
        f'user-agent = "{found.get("user_agent") or "Mozilla/5.0"}"',
        'header = "Accept: application/json"',
        f'header = "Originator: {found.get("originator") or "chatgpt.com"}"',
    ]
    if found.get("proxy"):
        lines.append(f'proxy = "{found["proxy"]}"')
    lines += [f'header = "Cookie: {name}={value}"' for name, value in cookies.items()]
    return "\n".join(lines) + "\n"


def _curl(cfg: str) -> tuple[int, str, str]:
    """跑一次 curl。返回 `(退出码, 响应体, 错误说明)`。"""
    if not os.path.exists(CURL):
        return -1, "", f"{CURL} 不存在：这个体检要在宿主上跑（容器里没有 curl）"
    with tempfile.NamedTemporaryFile("w", suffix=".curlrc", delete=False) as handle:
        handle.write(cfg)
        path = handle.name
    os.chmod(path, 0o600)
    try:
        done = subprocess.run([CURL, "--config", path], capture_output=True,
                              text=True, timeout=TIMEOUT + 15)
    except subprocess.TimeoutExpired:
        return -1, "", "curl 超时"
    finally:
        os.unlink(path)
    tail = done.stderr.strip().splitlines()[-1] if done.stderr else ""
    return done.returncode, done.stdout, tail


def _exp_of(token: str) -> float:
    """JWT 的 `exp`；读不出来返回 0。"""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload)).get("exp") or 0)
    except Exception:                             # noqa: BLE001
        return 0.0


def page_signed_in(body: str) -> bool:
    """页面里有没有**账号自己的东西**。见模块文档：这是唯一分辨得出来的判据。"""
    return bool(re.search(r'"email":"[^"]+"', body)
                or re.search(r'"planType":"[a-z_]+"', body)
                or re.search(r'"id":"user-[^"]+"', body))


def _probe_one(found: dict, run=None) -> tuple[str, str]:
    """取一次聊天页，返回 `(结论, 说明)`。

    `run` 默认在**调用时**取 `_curl`，不写进默认参数：默认参数在函数定义时
    就绑定了，而那样测试替换 `fleet_health._curl` 是不生效的——替换不生效的
    测试会一路走到真实的网络上去（实测：一轮跑了 60 秒，然后对着真上游
    断言假 cookie 的结果）。
    """
    run = run or _curl
    code, body, err = run(_curl_config(found, PAGE_URL))
    if code != 0 and not body:
        return "unreachable", (err or f"curl 退出码 {code}")[:80]
    if code in (401, 403):
        return "dead", f"HTTP {code}"
    if not body:
        return "odd", "空的响应体"
    if page_signed_in(body):
        return "alive", f"页面 {len(body) // 1024} KB，带账号数据"

    # 页面是匿名的。**再说一句这个号的凭据还剩多少**：会话端点答得出令牌，
    # 说明它离「能用」只差一份浏览器采来的凭据；答不出，就是彻底过期了。
    # 两种都要重新收割，但理由不同，而理由决定去查什么。
    code2, body2, _ = run(_curl_config(found, SESSION_URL))
    try:
        token = (json.loads(body2) or {}).get("accessToken") or ""
    except ValueError:
        token = ""
    if token:
        exp = _exp_of(token)
        left = (f"，令牌已过期 {-int((exp - time.time()) / 3600)} 小时"
                if exp and exp <= time.time() else "，令牌还没过期")
        return "api-only", f"页面匿名（{len(body) // 1024} KB），但会话端点答得出令牌{left}"
    return "dead", f"页面匿名（{len(body) // 1024} KB），会话端点也不答令牌"


def _rows_on(db: Db, tier: str | None) -> list[dict]:
    def job(conn):
        from . import accounts
        sql = """SELECT a.account_id, a.tier, a.purpose, a.status, e.url AS proxy
                 FROM accounts a LEFT JOIN egress e ON e.egress_id = a.egress_id"""
        args: tuple = ()
        if tier:
            sql += " WHERE a.tier=?"
            args = (tier,)
        sql += " ORDER BY a.purpose, a.tier, a.account_id"
        out = []
        for row in conn.execute(sql, args):
            account_id = str(row["account_id"])
            # 凭据行**独立于状态**地查一次：停用的号也要能回答「它有没有凭据」。
            stamp = conn.execute(
                """SELECT created_at FROM account_credentials WHERE account_id=?
                   ORDER BY version DESC LIMIT 1""", (account_id,)).fetchone()
            found = accounts.credentials_for_on(conn, account_id)
            written = -1
            if stamp is not None:
                written = max(0, (int(time.time()) - int(stamp["created_at"])) // 86400)
            out.append({**dict(row), "cred": found, "written_days": written,
                        "has_credential": stamp is not None})
        return out

    return db.read_now(job)


def _pause(conn, probes: list[Probe]) -> None:
    """停用 + 记待办。理由写进待办里，因为「为什么这个号下线了」是下次要看的第一句。"""
    from . import clock, ops
    at = clock.now()
    for probe in probes:
        conn.execute("UPDATE accounts SET status='paused' WHERE account_id=?",
                     (probe.account_id,))
        ops.enqueue_on(conn, ops.ACCOUNT_DEAD, probe.account_id,
                       f"{probe.tier}/{probe.purpose} 的会话没了（{probe.note}）；"
                       f"停了等重新收割", at)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="号池体检：哪些号今天能进聊天")
    parser.add_argument("--db", default=settings.db_path)
    parser.add_argument("--tier", default="", help="只看某一档（free/plus/pro）")
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--pause-dead", action="store_true",
                        help="把真的没会话的号停用并记一条待办（不自动做，见下）")
    args = parser.parse_args(argv)

    db = Db(args.db)
    if not db.read_now(lambda c: c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone()):
        print(f"这个库还没有建表：{args.db}", file=sys.stderr)
        return 2

    rows = _rows_on(db, args.tier or None)
    if not rows:
        print("池子里没有号")
        return 0
    if not os.path.exists(CURL):
        print(f"**{CURL} 不在**：这个体检要在宿主上跑（见模块文档）。", file=sys.stderr)
        return 2

    def one(row: dict) -> Probe:
        base = dict(account_id=row["account_id"], tier=row["tier"],
                    purpose=row["purpose"], status=row["status"],
                    written_days=row["written_days"],
                    egress="有" if row["proxy"] else "直连")
        if row["status"] != "active":
            note = ("号是停用状态，本来就不发"
                    + ("；库里有一份凭据" if row["has_credential"] else "；库里也没有凭据"))
            return Probe(**base, verdict="paused", note=note)
        if row["cred"] is None:
            return Probe(**base, verdict="no-credential", note="没有凭据（没收割过）")
        verdict, note = _probe_one(row["cred"])
        return Probe(**base, verdict=verdict, note=note)

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        probes = list(pool.map(one, rows))

    width = max(len(p.account_id) for p in probes)
    print(f"{'号':<{width}}  {'档':<5} {'用途':<5} {'状态':<7} {'出口':<5} {'凭据行(天)':>9}  结论")
    for probe in sorted(probes, key=lambda p: (p.usable, p.verdict, p.tier)):
        age = "-" if probe.written_days < 0 else str(probe.written_days)
        print(f"{probe.account_id:<{width}}  {probe.tier:<5} {probe.purpose:<5} "
              f"{probe.status:<7} {probe.egress:<5} {age:>9}  "
              f"{probe.verdict}{'  ' + probe.note if probe.note else ''}")

    tally: dict[str, int] = {}
    for probe in probes:
        tally[probe.verdict] = tally.get(probe.verdict, 0) + 1
    print()
    print("；".join(f"{name} {count}" for name, count in sorted(tally.items())))
    usable = [p for p in probes if p.usable]
    # 停用名单：**页面渲染不出来的号都不该留在货架上**——买家付了钱进去看到
    # 的是匿名档，那正是用户 2026-10-15 报的那个「会话已过期」。
    broken = [p for p in probes if p.verdict in ("dead", "api-only")]
    print(f"能用 {len(usable)} 个／{len(probes)} 个"
          + (f"；渲染不出账号的 {len(broken)} 个" if broken else ""))

    if broken and not args.pause_dead:
        # **不自动停用。** 「健康了自动换、坏了自动停」是产品明确划到范围外的自动化，
        # 而且停一个号影响的是一车人。这里只把该做的事说清楚，动手的是人。
        print(f"这 {len(broken)} 个号的页面渲染不出乘客的账号，但它们**还在卖**——"
              f"买到的乘客点进聊天只会看到一个没有历史的 ChatGPT。"
              f"加 --pause-dead 停用（可逆）。")
    if args.pause_dead and broken:
        db.write_now(lambda conn: _pause(conn, broken))
        print("已停用并各记一条待办：" + ", ".join(p.account_id for p in broken))

    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
