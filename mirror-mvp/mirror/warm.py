"""部署之后把 Cloudflare 边缘缓存预热一遍。

    docker exec mirror-mvp python -m mirror.warm --account <上游账号> [--seat seat-1]

## 为什么这是一步必须做的事

**实测**（2026-10-14，同一台机器、同一条线路）：刚部署完的第一次加载落在「CF
缓存全冷」上，实测 **59.9 秒**才出输入框；边缘热了之后是 4.5–6.3 秒（冷启）/
1.9–3.0 秒（热启）。也就是说：不预热，**第一个来的真人**替所有人付这 60 秒。

这件事和「上游换 bundle」是同一个问题的两半：上游一发新版，我们的文档与资产
指纹就变了，而边缘缓存按 URL 存——所以每次部署、每次 bundle 变化之后都要再来一次。

## 它做什么、不做什么

只发**读**请求：先要一张席位票据（`seats.issue_pass`，票值绝不打印），用它取一次
聊天页，再把页面里引用的资源各取一次——**每一条都经过边缘**，目的就是让 CF 把这些
URL 存下来。不发送任何消息、不碰用量统计。

页面里要取的资源都在我们自己的域名下（同源的 `/cdn/…`、回复渲染器
`dil.chatshare.tv`、深研究组件那几个 `connector-openai-*.chat.chatshare.tv`）。
别的主机（上游的 CDN、统计信标）不取：把请求打到别人家去不是预热该做的事。

## 输出什么

一条一行的状态码、字节数、耗时，够看出冷的那一次有多慢、热了之后多快。
**票据不进输出**（`_log` 只有状态码、字节数、耗时）。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from urllib.parse import urljoin, urlsplit

from curl_cffi import requests as curl

from .seats import issue_pass, pass_key

_ASSET = re.compile(r"""["'(]([^"'()\s]+\.(?:js|mjs|css|woff2?|json|png|svg|webp))""")
_MAX_ASSETS = 120


def _key() -> bytes | None:
    """签名钥匙，**没有就返回 None**（而不是让 `pass_key` 回退到本地钥匙）。

    `pass_key("")` 会给一把只在本次进程里有效的本地钥匙（`mint.py` 的注释里写了
    为什么那样是对的）。但预热**不能**走那条路：在笔记本上跑出来的票服务端不认，
    于是会打出一屏 401，看着像「预热过了」，而边缘一点没热。所以这里只认环境变量。
    """
    secret = os.environ.get("MIRROR_CARPOOL_KEY") or ""
    return pass_key(secret) if secret else None


def _is_ours(url: str) -> bool:
    """这个 URL 是不是我们自己域名下的（同源相对路径也算）。"""
    host = urlsplit(url).netloc.lower()
    if not host:
        return True
    return host == "chatshare.tv" or host.endswith(".chatshare.tv")


def _log(name: str, code: int, size: int, seconds: float) -> None:
    print(f"  {code}  {size / 1024:8.1f} KB  {seconds:6.2f}s  {name[:96]}", flush=True)


async def warm(base: str, account: str, seat: str, seconds: int = 900) -> int:
    """取一遍页面与它引用的资源。返回取成功的资源条数。"""
    key = _key()
    if key is None:
        # 钥匙只在容器里有；在笔记本上签出来的票是无效的，那正是该有的失败方式。
        print("没有签名钥匙（MIRROR_CARPOOL_KEY）：预热只能在容器里跑。")
        return 0
    value, _age = issue_pass(key, account, seat, time.time() + seconds)
    jar = {"__chatshare_seat": value}

    async with curl.AsyncSession(impersonate="chrome") as session:
        began = time.monotonic()
        page = await session.get(base + "/", cookies=jar, timeout=60,
                                 allow_redirects=False)
        _log("GET / （聊天页）", page.status_code, len(page.content),
             time.monotonic() - began)
        if page.status_code != 200:
            print("  页面不是 200：先看这一条，别急着提资源。")
            return 0

        wanted: list[str] = []
        for match in _ASSET.finditer(page.text):
            url = urljoin(base + "/", match.group(1))
            if _is_ours(url) and url not in wanted:
                wanted.append(url)
        ok = fail = 0
        for url in wanted[:_MAX_ASSETS]:
            began = time.monotonic()
            try:
                got = await session.get(url, cookies=jar, timeout=60,
                                        allow_redirects=False)
            except Exception as exc:              # 一条取不到不该中断整趟
                print(f"  ERR  {type(exc).__name__}  {url[:96]}", flush=True)
                fail += 1
                continue
            _log(url.split("://", 1)[-1], got.status_code, len(got.content),
                 time.monotonic() - began)
            ok, fail = (ok + 1, fail) if got.status_code < 400 else (ok, fail + 1)
    print(f"共取到 {ok} 条资源，{fail} 条失败。**再跑一遍应当明显更快**——"
          f"那说明边缘已经热了。")
    return ok


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="预热边缘缓存")
    parser.add_argument("--base", default="https://chat.chatshare.tv")
    parser.add_argument("--account", required=True,
                        help="上游账号 id（池子里 dd4588db-… 那个样子）")
    parser.add_argument("--seat", default="seat-1")
    parser.add_argument("--seconds", type=int, default=900,
                        help="票据有效期（秒），只为这一次预热")
    args = parser.parse_args(argv)
    asyncio.run(warm(args.base, args.account, args.seat, args.seconds))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
