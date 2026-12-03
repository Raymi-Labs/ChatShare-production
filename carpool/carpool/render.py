"""模板渲染。

## 过滤器都是纯函数

没有一个过滤器会去读库或者调 `clock.now()`。时间作为 `now` 一次性传进来，
所以**同一个页面上所有的「还剩几天」都是同一个时刻算出来的**。
不这样做的话，页面顶部写「还剩 3 天」、底部写「还剩 2 天」是可能的。

## `render` 强制要求传 `user`

忘了传 `user` 会抛 `TypeError`，而不是渲染出一个「未登录」的页面。
匿名页面要显式写 `user=None`。这挡住的是一类很难发现的错误：
登录页面因为少传一个变量而显示成未登录的样子，而它看起来是对的。
"""
from __future__ import annotations

import hashlib
import math
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from . import clock
from .config import settings
from .web import says
from .csrf import token_for
from . import admins

_HERE = Path(__file__).parent
_TEMPLATES = _HERE / "templates"
_STATIC = _HERE / "static"


def _asset_version() -> str:
    """CSS 的内容哈希。改了样式就是新 URL，不用等缓存过期。"""
    css = _STATIC / "app.css"
    if not css.exists():
        return "0"
    return hashlib.sha256(css.read_bytes()).hexdigest()[:10]


ASSET_VERSION = _asset_version()


def support_qr_url(group: str) -> str:
    """客服群二维码的 URL。**按群号找文件**：`static/qq-<群号>.png`。

    换群的时候换的是文件名，而不是「内容变了、URL 没变」的一张贴图——后者会被
    浏览器和 CDN 稳稳地缓存住，用户扫到的是旧群的码，而页面上没有任何东西显示
    它是旧的。文件不在就返回空串，模板于是只显示群号（比显示一张 404 破图好）。
    """
    name = f"qq-{group}.png"
    return f"/static/{name}" if group and (_STATIC / name).is_file() else ""


def _money(minor: int) -> str:
    """分 → 「¥51」。整元不显示小数。"""
    if minor % 100 == 0:
        return f"¥{minor // 100}"
    return f"¥{minor / 100:.2f}"


def _day(at: int) -> str:
    """「10 月 29 日」。北京时间——用户手机上的日期就是这个。"""
    moment = datetime.fromtimestamp(at, clock.BEIJING)
    return f"{moment.month} 月 {moment.day} 日"


def _moment(at: int) -> str:
    moment = datetime.fromtimestamp(at, clock.BEIJING)
    return moment.strftime("%Y-%m-%d %H:%M")


def _left(ends_at: int, now: int) -> str:
    """剩余时间。

    **超过 3 天显示日期，3 天以内改倒计时。** PRD 03 定的，而它是对的：
    「10 月 29 日到期」在还早的时候更有用（可以安排），
    「还剩 2 天 5 小时」在快到的时候更有用（会有紧迫感）。
    """
    span = ends_at - now
    if span <= 0:
        return "已到期"
    if span > 3 * clock.DAY:
        return f"{_day(ends_at)}到期"
    days, rest = divmod(span, clock.DAY)
    hours = rest // clock.HOUR
    if days:
        return f"还剩 {days} 天 {hours} 小时"
    if hours:
        return f"还剩 {hours} 小时"
    return f"还剩 {max(1, span // clock.MINUTE)} 分钟"


def _days_left(ends_at: int, now: int) -> int:
    """向上取整的剩余天数。用来决定提醒条的措辞和颜色。"""
    return max(0, math.ceil((ends_at - now) / clock.DAY))


def _ago(at: int, now: int) -> str:
    """多久以前。**给「心跳还新不新」这类问题用的**，所以是单调递减的措辞。

    和 `_left`（还剩多久）相反：那个越接近零越紧张，这个越接近零越安心。
    """
    if not at:
        return "没有记录"
    span = max(0, now - at)
    if span < 90:
        return "刚刚"
    if span < 3600:
        return f"{span // 60} 分钟前"
    if span < 86400:
        return f"{span // 3600} 小时前"
    return f"{span // 86400} 天前"


def _agent(raw: str) -> str:
    """User-Agent → 「Chrome · macOS」。认不出就说认不出。

    这是给用户看自己的登录设备用的。认不出时显示原始串没有意义
    （他看不懂），显示「未知设备」是诚实的。
    """
    if not raw:
        return "未知设备"
    browser = next((name for name in ("Edg", "Chrome", "Firefox", "Safari")
                    if name in raw), None)
    system = next((label for key, label in (
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
        ("Mac OS X", "macOS"), ("Windows", "Windows"), ("Linux", "Linux"),
    ) if key in raw), None)
    if browser == "Edg":
        browser = "Edge"
    if browser and system:
        return f"{browser} · {system}"
    return browser or system or "未知设备"


env = Environment(
    loader=FileSystemLoader(_TEMPLATES),
    autoescape=True,
    # 模板里拼错变量名会抛错，而不是静默渲染成空白。
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
env.filters.update(money=_money, day=_day, moment=_moment, agent=_agent,
                  ago=_ago)
env.globals.update(asset_version=ASSET_VERSION, left=_left, days_left=_days_left)

# Turnstile 的**站点密钥**（公开的那一半）作为全局，模板里直接 `if turnstile_site`。
# 私钥不进模板，它只在服务端被 `turnstile.verify` 用。
env.globals["turnstile_site"] = settings.turnstile_site


def render(request: Request, template: str, *, user: Any, status_code: int = 200,
           **context: Any) -> HTMLResponse:
    """渲染一个页面。

    `user` 是关键字且必传——忘了传会抛 `TypeError`，而不是渲染出一个
    看起来正常的未登录页面。匿名页面显式写 `user=None`。

    提示条在这里统一处理：**每个页面都从 `?m=` 取**，所以路由不需要
    记得把它传下去，而它又只能是 `web.SAYS` 里的那几句话。
    """
    msg, tone = says(request.query_params.get("m"))
    page = env.get_template(template).render(
        request=request, user=user, now=clock.now(), msg=msg, tone=tone,
        admin_csrf=token_for(request.cookies.get(admins.COOKIE, "")),
        here=context.pop("here", ""), **context,
    )
    return HTMLResponse(page, status_code=status_code)
