"""让沙箱资源在「有人来要」之前就先有一份。

2026-09-14 那次事故真正难堪的地方不是上游漏传了 JS，而是**我们无从回放**：留档是空的。
它是空的，因为它只在「上游成功下发过一次」时才学 —— 而容器重启之后、上游崩掉之前，
未必有人成功加载过 widget。等故障发生再去取，取不到；去翻客户端缓存，也翻不到
（我们自己下的 `no-cache` 让客户端每次复用都回源校验，上游 404 一到，正文就被客户端丢了）。

所以留档必须主动预热，而不是被动等流量：启动后取一次沙箱引导页，把引导页引用的
`/assets/...` 一并取回来存下，之后定期重取（上游轮换 bundle 哈希时会自动跟上 ——
每次都重新解析当时的引导页，不需要硬编码任何文件名）。

为什么这件工作不必知道站点域名：留档存的是**上游原文**（见 gateway/sandbox_cache.py
节首），改写发生在下发/回放的那一刻、用那次请求自己的域名。域名只存在于真实请求的
Host 里，预热拿不到也不该去猜。

流量很小：一轮 = 一次引导页 + 它引用的两三个资源。上游坏掉时这一轮会失败，那是预期的 ——
它只在能取到时刷新，取不到时安静退开，手上那份仍然有效。
"""
from __future__ import annotations

import asyncio
import re

import utils.configs as configs
from gateway import sandbox_cache
from utils.Client import Client
from utils.Logger import logger

WARM_INTERVAL_SECONDS = 6 * 3600
# 启动后先让位给真正的服务：预热不急，它要防的是几小时后的故障。
STARTUP_DELAY_SECONDS = 20

# 引导页里引用资源就这两种写法（`<script src>` 与 `<link href>`），且都是根相对路径。
_ASSET_REF = re.compile(r'(?:src|href)="(/assets/[^"]+)"')


def referenced_assets(shell: str) -> list[str]:
    """引导页引用的资源路径，已归一成留档用的写法（`assets/x.js`），去重且保序。

    归一化必须与请求路径一致：connector 主机的请求路径是 `assets/x.js`（无前导斜杠），
    对不上就等于预热存了、故障时查不到。
    """
    seen, out = set(), []
    for ref in _ASSET_REF.findall(shell or ""):
        path = ref.lstrip("/")
        if path and path not in seen:
            seen.add(path)
            out.append(path)
    return out


async def _fetch(base: str, path: str):
    """按请求路径同一条出网路径取上游原文，返回 (status, body, content_type)。"""
    from chatgpt.fp import get_fp
    from gateway.reverseProxy import _request_with_retry

    fp = get_fp("").copy()
    proxy_url = fp.pop("proxy_url", None)
    impersonate = fp.pop("impersonate", "safari15_3")
    headers = {"accept": "*/*"}
    if fp.get("user-agent"):
        headers["user-agent"] = fp["user-agent"]

    def client_factory():
        return Client(proxy=proxy_url, impersonate=impersonate)

    r, client = await _request_with_retry(
        "GET", f"{base}/{path}", params=None, headers=headers, cookies=None,
        data=None, max_attempts=2, client_factory=client_factory, path=path)
    try:
        return r.status_code, await r.atext(), r.headers.get("content-type", "")
    finally:
        await client.close()


async def warm_once(reason: str = "scheduled") -> dict:
    """取一轮引导页 + 它引用的资源。任何异常都不抛出：这是后台任务，不是请求路径。"""
    from gateway.reverseProxy import ECOSYSTEM_SANDBOX_BASE_URL as base

    summary = {"reason": reason, "shell": 0, "assets": 0, "stored": 0, "failed": []}
    try:
        status, shell, ctype = await _fetch(base, "")
    except Exception as e:
        logger.warning(f"[sandbox_warm] phase=failed reason={reason} step=shell "
                       f"error={type(e).__name__}")
        return summary
    if status != 200 or not shell:
        # 上游此刻取不到就什么都不做：手上那份（如果有）仍然有效，覆盖它才是真正的损失。
        logger.warning(f"[sandbox_warm] phase=failed reason={reason} step=shell status={status}")
        return summary

    summary["shell"] = len(shell)
    sandbox_cache.store(base, "", shell, ctype)
    assets = referenced_assets(shell)
    summary["assets"] = len(assets)

    for asset in assets:
        try:
            astatus, body, actype = await _fetch(base, asset)
        except Exception as e:
            summary["failed"].append(f"{asset}:{type(e).__name__}")
            continue
        if astatus == 200 and body:
            if sandbox_cache.store(base, asset, body, actype):
                summary["stored"] += 1
        else:
            summary["failed"].append(f"{asset}:{astatus}")

    log = logger.info if not summary["failed"] else logger.warning
    log(f"[sandbox_warm] phase=done reason={reason} shell_bytes={summary['shell']} "
        f"assets={summary['assets']} stored={summary['stored']} "
        f"failed={','.join(summary['failed']) or '-'} "
        f"held={len(sandbox_cache.stored_paths(base))}")
    return summary


async def _loop():
    await asyncio.sleep(STARTUP_DELAY_SECONDS)
    while True:
        try:
            await warm_once(reason="scheduled")
        except Exception as e:
            logger.warning(f"[sandbox_warm] phase=failed step=loop error={type(e).__name__}")
        await asyncio.sleep(WARM_INTERVAL_SECONDS)


def start_warmup():
    """挂到启动钩子上。网关关掉时没有沙箱可预热，直接说明并退开（不静默）。"""
    if not configs.enable_gateway:
        logger.info("[sandbox_warm] disabled: ENABLE_GATEWAY is off")
        return
    asyncio.create_task(_loop())
    logger.info(f"[sandbox_warm] scheduled: first run in {STARTUP_DELAY_SECONDS}s, "
                f"then every {WARM_INTERVAL_SECONDS}s")


from app import app as _app


@_app.on_event("startup")
async def _on_startup():
    start_warmup()
