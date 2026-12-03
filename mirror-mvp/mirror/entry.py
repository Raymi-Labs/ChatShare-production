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
                headers={"x-carpool-key": key},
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
<body style="font-family:system-ui,sans-serif;padding:24px">正在进入…</body></html>
"""

# What a passenger sees when the ticket does not work. It is a dead end unless it
# offers the way out, and the way out is always the same: go back to the carpool
# site and click again, because tickets are single-use and short-lived.
_REFUSED = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>进入链接无效</title></head>
<body style="font-family:system-ui,-apple-system,'PingFang SC',sans-serif;
             max-width:420px;margin:12vh auto;padding:0 24px;color:#20372e">
<h1 style="font-size:19px;margin:0 0 10px">这个进入链接用不了</h1>
<p style="color:#587267;line-height:1.7;margin:0 0 20px;font-size:14px">
进入链接只能用一次，而且一分钟内有效。回到网站重新点一次「进入聊天」就行。</p>
<a href="%s" style="display:inline-block;background:#0b7b5e;color:#fff;
   text-decoration:none;padding:10px 20px;border-radius:999px;font-size:14px">
回到 ChatShare</a>
</body></html>
"""


def landed(destination: str = '/') -> str:
    if not re.fullmatch(r'/c/[A-Za-z0-9_-]{1,128}', destination):
        return _LANDED
    return _LANDED.replace('location.replace("/")', 'location.replace("' + destination + '")').replace('content="0;url=/"', 'content="0;url=' + destination + '"')


def refused(carpool_origin: str) -> str:
    return _REFUSED % (carpool_origin or "/")
