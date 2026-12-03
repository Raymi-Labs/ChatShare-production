"""The front door from the carpool site: `/enter?t=<ticket>`.

Two processes, two origins. The passenger logs in over there; the chat happens
here. This is the one place where "who is this, and which seat are they in"
crosses between them.

**The ticket is redeemed server-side.** The browser carries an opaque string and
learns nothing from it: the seat comes back on a connection the browser is not
part of. That is the entire point of the handoff — a seat number decides whose
conversations you see, so it cannot be something a client gets to state. The
stand-in page this replaces let anybody click any seat, which was fine for
walking the isolation and is not fine for a product.

**A redemption is final.** The carpool side burns the ticket atomically, so a
replayed URL — out of history, out of a Referer, out of a shared link — fails.
That means this handler must not retry a failed redemption hoping for better
luck: a timeout after the write has landed would burn the ticket, and a retry
would then fail for a passenger whose ticket was perfectly good. One attempt,
and an error page that tells them to go back and click again.

Nothing here reads the business database. This process gets one fact per entry —
the seat — over one call, and holds no connection to the tables that hold
users, orders or money.
"""
from __future__ import annotations

import logging
import re

from curl_cffi.requests import AsyncSession, RequestsError

from . import seats
from .observability import internal_headers

log = logging.getLogger("mirror.entry")

PATH = "enter"

# Where the carpool site tells us a seat changed hands. Same shared key as the
# redemption call, in the other direction.
RELEASE_PATH = "__chatshare/seat-released"

# How long to wait for the carpool site. It is usually a local hop, so a second
# would do; three keeps a loaded box from failing a passenger who is fine.
TIMEOUT = 3.0


class Rejected(Exception):
    """The ticket did not resolve. Never says why — see the module docstring."""


def _who_of(answer_body: object) -> seats.Pass | None:
    """The redemption's answer as the two facts that have to hold together.

    Both or neither. A seat without an account cannot be honoured — every
    account has its own `seat-1` — and an account without a seat addresses
    nothing. Either one missing is a refusal, not a partial pass.
    """
    if not isinstance(answer_body, dict):
        return None
    seat = seats.valid_seat(str(answer_body.get("seat", "")))
    account_id = seats.valid_account(str(answer_body.get("account_id", "")))
    if seat is None or account_id is None:
        return None
    binding_id = str(answer_body.get("binding_id", ""))
    if not re.fullmatch(r"b-[0-9]+", binding_id):
        return None
    grant_id = str(answer_body.get("grant_id", ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", grant_id):
        return None
    return seats.Pass(account_id=account_id, seat=seat, binding_id=binding_id, grant_id=grant_id)


async def redeem(ticket: str, origin: str, key: str) -> tuple[seats.Pass, float]:
    """Trade a ticket for a seat, the account it is on, and when it ends.

    Raises `Rejected` on anything short of success, including an answer that
    names a seat this process could not write into a pass, leaves out which
    account it is on, or leaves out when it ends: a pass with no end would
    outlive the thing it was issued for, and a pass with no account cannot be
    honoured at all — every account has its own `seat-1`.

    `curl_cffi` rather than a second HTTP client: it is already the one
    dependency this process has for talking to anything, and a request that
    never leaves the host does not need a different one.
    """
    if not ticket or len(ticket) > 120:
        raise Rejected("bad ticket")
    try:
        async with AsyncSession() as client:
            answer = await client.post(
                f"{origin}/internal/entry/consume",
                json={"ticket": ticket},
                headers=internal_headers(key),
                timeout=TIMEOUT,
            )
    except RequestsError as error:
        # The carpool site is unreachable. Distinguished from a bad ticket in the
        # log because the operator's response is different, but not in what the
        # passenger sees.
        log.warning("entry: carpool unreachable: %s", type(error).__name__)
        raise Rejected("carpool unreachable") from error

    if answer.status_code != 200:
        log.info("entry: ticket refused (%s)", answer.status_code)
        raise Rejected("ticket refused")
    try:
        answer_body = answer.json()
        who = _who_of(answer_body)
        ends_at = float(answer_body["ends_at"])
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise Rejected("unreadable answer") from error
    if who is None:
        raise Rejected("no usable seat in answer")
    return who, ends_at


# The page that lands after a successful redemption. It clears the app's own
# persisted query cache before booting, for the reason spelled out at length in
# `seatpage`: without it the previous seat's sidebar is painted from localStorage
# before the first request goes out, and showing somebody else's conversation
# titles at all is the one thing this feature exists to prevent.
_LANDED = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>正在进入</title>
<noscript><meta http-equiv="refresh" content="0;url=/"></noscript>
<script>
try{
  var doomed=[];
  for(var i=0;i<localStorage.length;i++){
    var key=localStorage.key(i);
    if(key&&key.indexOf("cache/")===0)doomed.push(key);
  }
  for(var j=0;j<doomed.length;j++)localStorage.removeItem(doomed[j]);
}catch(error){}
location.replace("/");
</script></head>
<body class="landing">正在进入…</body></html>
"""

# What a passenger sees when the ticket does not work. It is a dead end unless it
# offers the way out, and the way out is always the same: go back to the carpool
# site and click again, because tickets are single-use and short-lived.
_REFUSED = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>进入链接无效</title></head>
<body>
<main class="card">
<h1>这个进入链接用不了</h1>
<p>进入链接只能用一次，而且一分钟内有效。回到网站重新点一次「进入聊天」就行。</p>
<a class="button" href="%s">回到 ChatShare</a>
%s
</main></body></html>
"""


def landed(destination: str = '/') -> str:
    if not re.fullmatch(r'/c/[A-Za-z0-9_-]{1,128}', destination):
        return _styled(_LANDED)
    return _styled(_LANDED.replace('location.replace("/")', 'location.replace("' + destination + '")').replace('content="0;url=/"', 'content="0;url=' + destination + '"'))



# 深林 (deep-forest) styling for the mirror's own pages. Values are the project
# tokens: ivory #F7F4EC, forest #0F3D2E, sand #EFEBDD, ink #17251F, line #DDD8C6.
# Fonts stay local (no external requests); systems without Noto Serif SC fall back
# to Songti/STSong, which is the same policy the sites use.
_PAGE_STYLE = """<style>
:root{--sl-forest:#0F3D2E;--sl-forest-hover:#1C5441;--sl-ivory:#F7F4EC;--sl-sand:#EFEBDD;
  --sl-ink:#17251F;--sl-line:#DDD8C6;--sl-muted:#4A5A52;--sl-muted-2:#5B6B63}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:var(--sl-ivory);color:var(--sl-ink);line-height:1.7;
  font-family:'Noto Sans SC','PingFang SC','Microsoft YaHei',system-ui,sans-serif;
  display:flex;align-items:center;justify-content:center;padding:6vh 16px 20vh}
.card{width:100%;max-width:560px;margin:0;padding:40px;background:#FBFAF6;
  border:1px solid var(--sl-line);border-radius:20px}
h1{margin:0 0 14px;font-size:26px;line-height:1.45;color:var(--sl-forest);font-weight:700;
  font-family:'Noto Serif SC','Songti SC',STSong,serif}
p{margin:0 0 18px;font-size:15px;color:var(--sl-muted)}
.button{display:inline-flex;align-items:center;justify-content:center;min-height:44px;
  padding:0 24px;border-radius:999px;background:var(--sl-forest);color:var(--sl-ivory);
  text-decoration:none;font-weight:700;font-size:15px}
.button:hover{background:var(--sl-forest-hover);color:var(--sl-ivory);text-decoration:none}
.link{color:var(--sl-forest);text-decoration:underline;text-underline-offset:3px}
.muted{color:var(--sl-muted-2);font-size:13px}
code{padding:2px 8px;border-radius:6px;background:var(--sl-sand);color:var(--sl-ink);
  overflow-wrap:anywhere;word-break:break-all;font-size:12px}
.landing{display:grid;place-items:center;min-height:70vh;color:var(--sl-muted);
  font-family:'Noto Serif SC','Songti SC',STSong,serif}
@media (max-width:480px){body{padding:4vh 12px 14vh}.card{padding:28px 22px}h1{font-size:23px}}
</style>"""



def _styled(page: str) -> str:
    return page.replace('</head>', _PAGE_STYLE + '</head>')


def refused(carpool_origin: str) -> str:
    from html import escape

    from .errorpage import current_request_id
    rid = escape(current_request_id())
    note = (f'<p class="muted" style="margin:24px 0 0">错误编号：<code data-request-id>{rid}</code></p>'
            if rid.strip() else '')
    return _styled(_REFUSED % (escape(carpool_origin or "/", quote=True), note))


def account_unavailable(carpool_origin: str) -> str:
    """Local page instead of the upstream signed-out shell (T1 fallback).

    The account behind this seat came back anonymous, so the upstream page would
    show its own login dialog. Never start official auth or auto-redirect.
    """
    from html import escape
    door = escape((carpool_origin.rstrip('/') + '/') if carpool_origin else '/', quote=True)
    return _styled(f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>账号暂时不可用 · ChatShare</title></head>
<body>
<main class="card">
<h1>这个账号暂时不可用</h1>
<p>当前席位所在的账号上游登录状态失效了，所以页面会要求登录。公益站无需你登录 OpenAI，也不要输入自己的账号。</p>
<p>请回公益首页重新进入，系统会为你分配其他可用账号；之前的对话保留在原账号，没有删除。若该档位暂时不可用，首页会显示提示。</p>
<p><a class="button" href="{door}">回公益首页重新进入</a></p>
</main></body></html>''')


def auth_recovery(carpool_origin: str) -> str:
    """A local exit from the official login route; never start official auth."""
    from html import escape
    door = escape((carpool_origin.rstrip('/') + '/') if carpool_origin else '/', quote=True)
    return _styled(f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>返回 ChatShare</title></head>
<body>
<main class="card">
<h1>浏览器进入了登录页面</h1>
<p>公益站无需你登录 OpenAI，也不要输入自己的账号。当前账号可能暂时不可用；请回公益首页，先点击「释放席位」，再点击 Plus 或 Pro 入口重新分配。已确认认证失效的账号不会接收新席位，健康账号仍优先保留历史。</p>
<p>其他标签若有未发送内容，请先保存。这里不会清除浏览器数据或自动重发问题。</p>
<p><a class="button" href="/">返回聊天</a></p>
<p><a class="link" href="{door}">重新进入公益站</a></p>
</main></body></html>''')
