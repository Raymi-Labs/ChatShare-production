"""Turnstile：注册、登录、找回密码之前先过一道人机验证。

## 它防的是什么

不是「反爬」，是**代刷**：注册接口会发信，登录接口会跑一次 10 万轮的
pbkdf2。两件事都能被一个循环脚本变成我们的成本。频率限制只能压住一个来源，
而 botnet 的每个来源都只打一次。

## 没配密钥时**放行**，并且要说出来

密钥缺失时 `enabled()` 是 False，验证整段跳过。方向是这样选的：

  * 配了才能生效的那种做法（缺失即拒绝）有一个致命的失败形态——**环境变量
    少一个，全站注册立刻不能用了**，而它在页面上表现为「人机验证没通过」，
    排查要花很久。
  * 反过来的失败形态是「少了密钥就少一道防线」，而这是**启动日志里看得见**的：
    `config.describe()` 会打 `turnstile=OFF`。

真正危险的是安静地降级，所以这里唯一必须做到的是「不安静」。

## 验证不通过时**拒绝**（fail closed）

`siteverify` 请求发不出去（网络、超时、5xx）时按不通过处理。反过来的话，
一个能让这条出网请求失败的人就绕过了整道验证。代价是 Cloudflare 抽风时
我们自己的注册也进不来——所以有超时上限，且失败会记日志。

## 令牌一次性

Cloudflare 那边保证一次性；我们不额外校验。**但要看返回的 `hostname`**：
它写着这次验证是在哪个站上做的，不是我们的域名就拒——那是别人把我们的
site key 嵌到他页面上刷的证据。
"""

from __future__ import annotations

import logging

from .config import settings

log = logging.getLogger("carpool")

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TIMEOUT = 8.0

# 表单里那个隐藏字段的名字。它是 Cloudflare 的小组件自己填的。
FIELD = "cf-turnstile-response"


def enabled() -> bool:
    return bool(settings.turnstile_site and settings.turnstile_secret)


async def _post(payload: dict) -> dict | None:
    """真的去问 Cloudflare。问不到返回 None。

    单独一个函数是为了测试能换掉它——**测试不该打外网**：那既慢又不确定，
    而这一条的错误答案会让整条注册链路在 CI 里随机变红。
    """
    import httpx

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as http:
            response = await http.post(VERIFY_URL, data=payload)
            return response.json()
    except Exception:                          # noqa: BLE001
        # 具体的异常类型不值得分类：超时、DNS、TLS、非 JSON，处理都一样。
        log.warning("Turnstile 验证请求失败", exc_info=True)
        return None


async def verify(token: str, remote_ip: str = "") -> bool:
    """这次人机验证过了没有。未配置时一律 True（见模块文档）。"""
    if not enabled():
        return True
    if not token:
        return False

    payload = {"secret": settings.turnstile_secret, "response": token}
    if remote_ip:
        payload["remoteip"] = remote_ip

    answer = await _post(payload)
    if not answer or not answer.get("success"):
        return False

    host = str(answer.get("hostname") or "")
    if host and _host_of(settings.public_origin) and host != _host_of(settings.public_origin):
        # 见模块文档最后一段。
        log.warning("Turnstile 的 hostname 不是本站：%s", host)
        return False
    return True


def _host_of(origin: str) -> str:
    return origin.split("//", 1)[-1].split("/", 1)[0].split(":", 1)[0]
