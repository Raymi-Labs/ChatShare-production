"""Cloudflare Turnstile 人机校验 —— 注册/登录页与管理后台登录页**共用一份**实现。

未配置 ``TURNSTILE_SITE_KEY`` / ``TURNSTILE_SECRET_KEY`` 时 :func:`enabled` 为
False，:func:`verify` 一律视为通过、:func:`context` 给出空 site key（模板据此不渲染
组件）。这条「未配置就跳过」的降级是刻意的：后台尤其不能因为少填一个环境变量把自己
锁在门外 —— 少一道校验是回退到加固前的行为，锁死则是事故。

网络不可达时 fail-open（可用性优先）：Turnstile 挂在 Cloudflare 上，siteverify 抖一下
不该让所有人登不进后台。
"""
import asyncio

import utils.client_ip as client_ip
import utils.configs as configs
from utils.Logger import logger

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
FORM_FIELD = "cf-turnstile-response"


def enabled() -> bool:
    """两项 key 都配了才算启用。"""
    return configs.turnstile_enabled()


def site_key() -> str:
    """模板里渲染组件用的公开 key；未启用返回空串。"""
    return configs.turnstile_site_key if enabled() else ""


def context() -> dict:
    """模板上下文片段。未启用时 site key 为空串，模板据此不渲染组件。"""
    return {"turnstile_site_key": site_key()}


def _siteverify_sync(secret: str, response: str, remoteip: str):
    """同步调用 siteverify（丢线程池执行，不阻塞事件循环）。"""
    from curl_cffi import requests as cffi_requests
    return cffi_requests.post(
        SITEVERIFY_URL,
        data={"secret": secret, "response": response, "remoteip": remoteip},
        timeout=8,
    ).json()


async def verify(request, token: str) -> tuple:
    """返回 ``(ok, err_msg)``。未启用视为通过；网络不可达 fail-open。"""
    if not enabled():
        return True, ""
    if not token:
        return False, "请完成人机验证"
    try:
        res = await asyncio.to_thread(
            _siteverify_sync, configs.turnstile_secret_key, token, client_ip.client_ip(request)
        )
    except Exception as e:
        logger.warning(f"[turnstile] 校验不可达，放行（fail-open）: {e}")
        return True, ""
    if res.get("success") is True:
        return True, ""
    logger.info(f"[turnstile] reject: {res.get('error-codes')}")
    return False, "人机验证未通过，请重试"
