"""Logging v2: a plain error page for top-level navigations the mirror itself refuses.

The ChatGPT front end fetches JSON and renders its own errors, so API responses
stay JSON (with ``request_id``). Only a browser *navigation* (``sec-fetch-mode:
navigate`` or an ``Accept`` that asks for HTML) gets this page, so a person who
lands on an error sees the number to quote.
"""
from __future__ import annotations

from html import escape

from . import observability as obs

TITLES = {
    400: ("请求无效", "这个链接或请求格式不正确。"),
    401: ("需要重新进入", "请回到 ChatShare 重新点一次「进入聊天」。"),
    403: ("无法访问", "当前席位没有权限访问这个页面，或功能未包含在套餐内。"),
    404: ("页面不存在", "链接可能已失效。"),
    409: ("状态已变化", "席位或页面版本已变化，请先保存未发送的草稿，再刷新。"),
    429: ("操作太频繁", "请稍等一会儿再试，不要连续刷新或重复发送。"),
    500: ("镜像出错了", "这次请求没有完成。已开始的回复和历史不会因此删除。"),
    502: ("上游暂时不可用", "请稍后重试。"),
    503: ("服务暂时不可用", "正在维护或负载过高，请稍后重试。"),
    504: ("上游响应超时", "请稍后重试，不要重复发送。"),
}


def navigating(request) -> bool:
    if request.method not in ("GET", "HEAD"):
        return False
    return (request.headers.get("sec-fetch-mode") == "navigate"
            or "text/html" in request.headers.get("accept", ""))


def current_request_id() -> str:
    ctx = obs.CURRENT.get()
    return (ctx.request if ctx else "") or ""


def page(status: int, *, home: str = "/", detail: str = "") -> str:
    title, message = TITLES.get(status, TITLES[500])
    rid = escape(current_request_id())
    extra = f'<p style="color:#587267;line-height:1.7;font-size:14px">{escape(detail)}</p>' if detail else ""
    retry = ('<a href="" style="display:inline-block;margin-right:10px;color:#0b7b5e">重试</a>'
             if status in (429, 500, 502, 503, 504) else "")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{status} · ChatShare</title></head>
<body style="font-family:system-ui,-apple-system,'PingFang SC',sans-serif;max-width:460px;margin:12vh auto;padding:0 24px;color:#20372e">
<p style="font-size:11px;letter-spacing:1.8px;color:#0b7b5e;margin:0">ERROR {status}</p>
<h1 style="font-size:21px;margin:8px 0 10px">{escape(title)}</h1>
<p style="color:#587267;line-height:1.7;margin:0 0 16px;font-size:14px">{escape(message)}</p>{extra}
<div style="border:1px solid #e5e9e3;border-radius:9px;padding:14px 16px;margin:16px 0">
<p style="font-size:12px;color:#587267;margin:0 0 6px">错误编号（联系客服时请提供）</p>
<code data-request-id style="font-size:14px;word-break:break-all">{rid}</code>
</div>
<p>{retry}<a href="{escape(home, quote=True)}" style="display:inline-block;background:#0b7b5e;color:#fff;text-decoration:none;padding:10px 20px;border-radius:999px;font-size:14px">回到 ChatShare</a></p>
</body></html>
"""
