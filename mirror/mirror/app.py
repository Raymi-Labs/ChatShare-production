"""M0: serve the official ChatGPT page from our domain and forward everything.

One catch-all route. No allowlist, no local reimplementation, no injected script:
this milestone exists to prove the transport, and every decision that would blur
that is deliberately absent. See README for what M0 is not.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from types import SimpleNamespace
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary, WeakValueDictionary

from curl_cffi.const import CurlECode
from curl_cffi.const import CurlWsFlag as WsFlag
from curl_cffi.requests import RequestsError, WebSocketClosed
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

from . import (
    admission,
    browser_session,
    capabilities,
    compress,
    entry,
    generated_files,
    guard,
    history_projection,
    identity,
    isolate,
    policy,
    public_tasks,
    quota,
    reader,
    rejections,
    research,
    rewrite,
    seatpage,
    seats,
    tab_binding,
    upload_admission,
    upload_flow,
)
from . import observability as obs
from .accounts import AccountSourceUnavailable
from .boundary import checked_path, screen_event
from .config import BAZAAR_ORIGIN, SANDBOX_PREFIX
from .cookies import domain_stripped, sensitive_name
from .lifetime import current as request_resources
from .lifetime import request_lifetime
from .pool import Pool
from .rewrite import HOP_BY_HOP
from .transport_timing import PoolAcquireTimeout
from .upstream import Gate

log = logging.getLogger("mirror")

METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
# One-shot notice that this entry landed on a different account than the
# visitor's last one. Read by the public site; carries no identity.
SWITCH_NOTICE_COOKIE = "cs_switched"
PROBE_BOOTSTRAP_SECONDS = 10

# Refuse to buffer anything larger than this; stream it instead. Rewriting is a
# whole-body operation, so an unbounded buffer is a memory bug waiting for a big
# file download.
MAX_BUFFER = 24 * 1024 * 1024

# A Host header is attacker-controlled and it is what every rewritten URL is
# pointed at, so it is validated rather than trusted.
_HOST_OK = re.compile(r"^[A-Za-z0-9.\-]+(?::\d{1,5})?$")


def _body_keys(raw: bytes) -> list[str]:
    """顶层键名，只给键名。日志里不该出现值——那是乘客的话、文件的名字，或者签名。"""
    try:
        doc = json.loads(raw)
    except ValueError:
        return []
    if isinstance(doc, dict):
        return sorted(str(k) for k in doc)[:14]
    return [f"<{type(doc).__name__}>"]


def _message_shape(raw: bytes) -> str:
    """发送体里 `messages` 那一层的形状：每段的键名 + 内容条目的类型。

    **只给键名和类型**：值是乘客的话、文件的名字、或者一个会话 id。这一层是判断
    「附件有没有被引用、叫什么名字」的唯一地方——实测顶层没有附件字段，而带附件的
    那一发被上游回 400。
    """
    try:
        doc = json.loads(raw)
    except ValueError:
        return "(not json)"
    rows = doc.get("messages") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return "(no messages)"
    out = []
    for row in rows[:3]:
        if not isinstance(row, dict):
            out.append(f"<{type(row).__name__}>")
            continue
        content = row.get("content")
        if isinstance(content, dict):
            parts = content.get("parts")
            shape = [f"<{type(part).__name__}>" for part in parts[:3]] \
                if isinstance(parts, list) else []
        elif isinstance(content, list):
            shape = [sorted(str(k) for k in part)[:6] if isinstance(part, dict)
                     else f"<{type(part).__name__}>" for part in content[:3]]
        else:
            shape = [f"<{type(content).__name__}>"]
        meta = row.get("metadata")
        out.append({"keys": sorted(str(k) for k in row)[:8], "content": shape,
                    "content_keys": (sorted(str(k) for k in content)[:8]
                                     if isinstance(content, dict) else None),
                    "metadata_keys": (sorted(str(k) for k in meta)[:8]
                                      if isinstance(meta, dict) else None),
                    "part_keys": ([sorted(str(k) for k in part)[:8]
                                   for part in content[:1] if isinstance(part, dict)]
                                  if isinstance(content, list) else None)})
    return json.dumps(out, ensure_ascii=False)[:400]


class UnsafeResponse(ValueError):
    pass


async def _read_bounded(upstream) -> bytes:
    out = bytearray()
    try:
        async for chunk in upstream.stream():
            if len(out) + len(chunk) > MAX_BUFFER:
                raise UnsafeResponse("response too large")
            out.extend(chunk)
        return bytes(out)
    finally:
        await upstream.close()


def _unsafe_response() -> Response:
    obs.decision("decode", "unsafe_upstream_response", 502)
    return JSONResponse({"error": {"code": "unsafe_upstream_response"}},
                        status_code=502, headers={"cache-control": "no-store"})


async def _screen_stream(source, screener, *, allow_json_lines=False):
    # SSE events, not arbitrary transport chunks, are the security boundary.
    # Nothing from an incomplete event is emitted. Cap one event, not the stream.
    pending = b""
    json_lines = None
    try:
        async for chunk in source:
            pending += chunk
            if json_lines is None and pending.strip():
                # The upload processor labels JSON lines as text/event-stream.
                # Only that exact route opts in; framing is fixed for the stream.
                json_lines = allow_json_lines and pending.lstrip().startswith(b'{')
            while True:
                boundary = re.search(rb"\n" if json_lines else rb"\r?\n\r?\n", pending)
                if boundary is None:
                    break
                frame, pending = pending[:boundary.end()], pending[boundary.end():]
                if len(frame) > MAX_BUFFER:
                    raise UnsafeResponse("event too large")
                if json_lines:
                    if not frame.strip():
                        continue
                    value = json.loads(frame)
                    if not isinstance(value, dict):
                        raise UnsafeResponse("invalid upload event")
                    yield (screener.scrub(json.dumps(value, ensure_ascii=False)) + "\n").encode()
                else:
                    yield screen_event(frame, screener)
            if len(pending) > MAX_BUFFER:
                raise UnsafeResponse("event too large")
        if pending:
            raise UnsafeResponse("incomplete SSE event")
    finally:
        await source.aclose()


# Types a body can be decoded, screened and rewritten as. The `_textual` test
# below is about *request* bodies; responses also carry scripts and XML, which
# must be rewritten (the bundle's own hostname literals) while images, fonts and
# other binary bodies must not be touched at all.
_TEXT_RESPONSE = frozenset({
    "application/javascript", "text/javascript", "application/x-javascript",
    "application/ecmascript", "application/xml", "application/xhtml+xml",
    "image/svg+xml",
})


def _screenable(content_type: str) -> bool:
    """Whether a response body may be decoded, screened and rewritten."""
    base = (content_type or "").split(";", 1)[0].strip().lower()
    if not base:
        return True                        # no type: the pre-2026 behaviour
    return (_textual(base) or base in _TEXT_RESPONSE
            or base.endswith("+xml"))


def _textual(content_type: str) -> bool:
    """Whether a request body is safe to decode and re-encode."""
    base = (content_type or "").split(";", 1)[0].strip().lower()
    return (base.startswith("text/") or base.endswith("+json") or base == "application/json"
            or base.endswith("/json") or base == "application/x-www-form-urlencoded")


def public_origin(request: Request, settings) -> str:
    """The origin the browser is actually on.

    Configured when we know it; otherwise derived from the Host header. The
    configured form matters for the sandbox: requests also arrive at
    `connector-openai-deep-research.<our host>`, and every rewrite must name the
    real origin rather than whichever alias happened to be used.
    """
    if settings.public_origin:
        return settings.public_origin
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    if not _HOST_OK.match(host):
        raise ValueError(f"refusing malformed Host: {host!r}")
    return f"{scheme}://{host}"


def route_of(request: Request, settings, path: str) -> tuple[str, str, bool]:
    """Which upstream serves this request: ("chat"|"sandbox"|"runner"|"deny", path, prefix_assets).

    The deep research widget is loaded from `<label>.<sandbox host>` — the
    frontend keeps only the hostname of the sandbox origin and prepends the
    connector's own label. Those names all point here, and they are served
    **in place**: whatever wrote that name into the frame also addresses it by
    that name when posting to it, so a redirect would leave the two talking
    about different origins and the messages would be dropped at both ends.

    The child's own `targetOrigin` — hardcoded to the official origin in its
    source — is rewritten to the *configured* public origin rather than to the
    name it was fetched under, which is what makes it match its parent.

    **A Host nobody configured is refused (`deny`), not routed.** Calling every
    non-apex host a sandbox meant an arbitrary name got the credential-free
    sandbox path and was served; the edge's 444 was then only an nginx
    accident, and direct-to-app traffic (or an entry regression) bypassed it
    (`test_n8`, 2026-11-20). The legitimate names are the apex, the runner, and
    labels **under the apex** — still not a closed list, so `connector-id-<hash>`
    and `mcp-app-<id>` keep working without this process learning them, but a
    foreign domain is no longer one of them. With no `public_origin` configured
    there is no apex to compare against; the old permissive behaviour is kept,
    because a laptop deployment addresses the app by whatever host it bound.
    """
    served = (request.headers.get("host") or "").lower()
    ours = urlsplit(settings.public_origin).netloc.lower() if settings.public_origin else ""
    # The reply widget's runner, before the sandbox catch-all below: it is the one
    # name of ours that is not a sandbox label. Matched exactly, not by prefix —
    # a label on some other domain is not ours to serve. See config.RUNNER_HOST.
    if served and served == settings.runner_site and served != ours:
        return "runner", path, False
    # Sandbox labels are subdomains of our own apex: `connector-openai-*`,
    # `mcp-app-<connectionId>` and `connector-id-<hash>` are the measured
    # production names, and new labels appear without this process learning
    # them. Those hosts never receive a seat cookie and are served
    # credential-free; see capabilities.PUBLIC_FAMILIES.
    if ours and served != ours:
        if served.endswith("." + ours):
            return "sandbox", path, False
        return "deny", path, False
    prefix = SANDBOX_PREFIX.strip("/")
    if path == prefix or path.startswith(prefix + "/"):
        return "sandbox", path[len(prefix):].lstrip("/"), True
    return "chat", path, False


# 一条发送的流里出现这个，才算这一轮真的结束。上游的 SSE 以 `data: [DONE]`
# 收尾（假上游与真实上游都验证过）；只看响应头 <400 会把 200 HTML、流内
# error、半途断流全记成成功。
DONE_MARKERS = (b"[DONE]", b"message_stream_complete")
# 流中两段数据之间最多允许多久没有新字节。首字节超时是另一个上限
# （`_send_timeout`），这里管的是「开了口之后卡住」。
STREAM_IDLE_SECONDS = 60.0


class IncompleteStream(RuntimeError):
    """Transport ended without an upstream completion marker."""


STREAM_HEARTBEAT_SECONDS = 15


async def _send_stream(source, sink, status: int, *, idle_budget=None):
    """把发送流原样转发，同时判定它是否真的完成，并把结局报给业务站。

    `sink(ok, detail)` 只在流结束时调用一次：正常结束、上游异常、乘客断开、
    空闲超时都会走到 finally。**不把异常吞掉**——浏览器仍然应该看到流断。
    """
    pending = b""
    failed = False
    done = False
    detail = "stream ended without completion"
    ok = False
    log.info("send stream start status=%s", status)
    next_chunk = None
    last_byte = time.monotonic()
    try:
        iterator = source.__aiter__()
        while True:
            try:
                # Always use the heartbeat path, whether or not we have an
                # idle_budget. Without heartbeats the browser (or any SSE
                # intermediary) may close the connection during a silent stretch
                # between upstream tokens — measured as `downstream_disconnected 1`
                # on long replies. The idle_budget path was already correct; extend
                # the same pattern to the no-budget case using STREAM_IDLE_SECONDS
                # as the total idle timeout and STREAM_HEARTBEAT_SECONDS as the
                # interval at which we probe and optionally send a keepalive comment.
                if next_chunk is None:
                    next_chunk = asyncio.ensure_future(iterator.__anext__())
                idle_limit = (idle_budget() if idle_budget is not None
                              else STREAM_IDLE_SECONDS)
                remaining = idle_limit - (time.monotonic() - last_byte)
                if remaining <= 0:
                    raise TimeoutError()
                ready, _ = await asyncio.wait(
                    (next_chunk,),
                    timeout=min(STREAM_HEARTBEAT_SECONDS, remaining))
                if not ready:
                    # No data yet — send a keepalive comment so the browser and
                    # any proxies between us know the connection is alive.
                    if not pending:
                        yield b': chatshare-keepalive\n\n'
                    continue
                chunk = next_chunk.result()
                next_chunk = None
                last_byte = time.monotonic()
            except StopAsyncIteration:
                break
            pending += bytes(chunk)
            while b"\n\n" in pending or b"\r\n\r\n" in pending:
                split = re.search(rb"\r?\n\r?\n", pending)
                frame, pending = pending[:split.start()], pending[split.end():]
                payload = b"\n".join(line[5:].lstrip(b" ") for line in frame.splitlines()
                                      if line.startswith(b"data:"))
                if payload == b"[DONE]":
                    done = True
                else:
                    try:
                        event = json.loads(payload)
                    except (ValueError, UnicodeDecodeError):
                        event = None
                    if isinstance(event, dict):
                        done |= event.get("type") == "message_stream_complete"
                        if event.get("error") or event.get("type") == "error":
                            failed = True
                            detail = "stream error: " + obs.stream_error_class(event)
            if len(pending) > MAX_BUFFER:
                raise ValueError("oversize SSE frame")
            yield chunk
        if not done and not failed and status < 400:
            raise IncompleteStream("stream ended without completion")
    except IncompleteStream:
        raise
    except (GeneratorExit, asyncio.CancelledError):
        # The downstream consumer closed the generator: a tab was closed, the
        # page refreshed, or the frontend aborted. That is not an upstream
        # failure, and counting it as one dilutes the real failure rate.
        # Ported from public mirror-mvp app.py:326-331 (2026-11-20 review).
        failed = "cancel"
        detail = "downstream disconnected"
        raise
    except TimeoutError:
        failed = True
        detail = f"stream idle for {int(idle_budget() if idle_budget else STREAM_IDLE_SECONDS)}s"
        raise
    except BaseException:
        failed = True
        detail = "stream failed"
        raise
    finally:
        ok = bool(done and not failed and status < 400)
        if ok:
            detail = "stream completed"
        log.info("send stream end ok=%s detail=%s", ok, detail)
        obs.emit('send', 'stream.source_end', ok=ok, status=status,
                 detail=('completed' if ok else 'cancelled' if failed == 'cancel'
                         else 'error' if failed else 'incomplete'), persist=False)
        try:
            sink(ok, detail)
        finally:
            if next_chunk is not None:
                next_chunk.cancel()
                await asyncio.gather(next_chunk, return_exceptions=True)
            await source.aclose()


# Headers that do not survive the hop. `client_owned` is deliberately *not*
# reused here: that set describes request headers, and dropping its
# `content-length` on the response side would push every pass-through body
# (images, fonts, wasm) onto chunked encoding for no reason.
RESPONSE_DROP = HOP_BY_HOP | {"content-encoding", "content-length", "etag", "content-md5", "digest", "set-cookie", "authorization", "proxy-authorization", "www-authenticate", "x-chatshare-sidebar-detail"}

# A second upstream, and it is not optional. The ad/OBI sync endpoint lives on
# `bzr.openai.com` and the frontend posts to it by absolute URL:
#
#     fetch("https://bzr.openai.com/v1/obi/sync", {mode:"cors", credentials:"include"})
#
# From the official origin that is a cross-origin call the host permits. From
# ours it is a cross-origin call the host does not, so the browser rejects it —
# and nothing in the bundle catches the rejection, so **the app never boots**.
# Measured: zero `/backend-api/` calls and no composer, with "Content failed to
# load" as the only thing the page says; stubbing that single fetch to a local 200
# took the same page from 0 API calls to 14. The host is therefore pulled onto our
# origin by `rewrite_text` like every other official host, and these are the paths
# that belong to somebody else's server.
_ALT_UPSTREAMS: tuple[tuple[str, str], ...] = (("v1/obi/", BAZAAR_ORIGIN),)


# The send. Everything a passenger does ends up here, and this is the one path
# whose outcome has to be reported back to the business site: the user's words
# for a failure are "I pressed send and nothing happened", and what actually
# happened only exists on this side (see `Pool.outcome`).
SEND_PATH = "backend-api/f/conversation"


def foreign_conversation_id(body: bytes, book, seat: str) -> str:
    """发送体里引用了**别人**的会话吗？返回那个 id，没有就空串。

    `conversation_id` 在新会话的第一发里是 null（实测：客户端自己造一个本地
    id，从不向服务端要）。非空就意味着「往一条已经存在的会话里追加」，
    而那必须先是这个席位的。ClaimScanner 在响应流里登记的是**事后**，
    不能拿它当授权。
    """
    if not body:
        return ""
    try:
        doc = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(doc, dict):
        return ""
    content_id = doc.get("conversation_id")
    if not isinstance(content_id, str) or not content_id:
        return ""
    # 2026-10-18：新构建第一次发送就带着客户端本地 id（`local-chatgpt:<uuid>`），
    # 而它从不发往服务端。把它当「别人的会话」会拒掉每一条带附件/不带附件的首发送。
    if content_id.startswith("local-chatgpt:"):
        return ""
    return "" if book.owns(content_id, seat) else content_id

# 同时在飞的生成，按 `(号, 席位)` 记。见 `admission.py`：限的是**一个席位**
# 最多两条（PRD Q55），号的**总**并发不设上限。
sends = admission.Sends()

# 发送那一发的**读超时**：上游在这些秒内一个字节都不发，就由客户端自己报错。
# 规格：`docs/design-v2/09-testing.md` §84「上游一直不出字 → **60 秒后明确报错
# （推理类 180 秒）**，不留空白回复」。
#
# 两个数而不是一个：推理类的第一字本来就慢，用 60 秒去卡它会把一次**正常的**
# 慢生成掐掉——那比「一直等」更坏。分辨办法只有请求体里那个模型名，而它是客户端
# 给的字符串，所以这里按子串认（认不出就按 60 秒，那是更快报错的一边）。
#
# 代价说清楚：这是**读**超时（没有字节就超时），所以它同样会掐掉**流中间**超过
# 这么久的空档。这是规格要的方向（「不留空白回复」优先于「尽量等」），但它确实是
# 一个取舍，而不是没有代价。
SEND_TIMEOUT_SECONDS = 60
REASONING_SEND_TIMEOUT_SECONDS = 180
REASONING_HINTS = ("think", "reason", "research", "pro", "sol", "luna", "terra",
                   "astra", "gpt-6")


def _upload_busy():
    obs.decision('capacity', 'upload_transport_busy', 503)
    return JSONResponse({'detail': '上传通道繁忙，本次请求尚未发送，请稍后重试。',
                         'code': 'upload_transport_busy'}, status_code=503,
                        headers={'retry-after': '5', 'cache-control': 'no-store', 'x-chatshare-upload-state': 'busy'})


def _upload_cooldown(delay):
    obs.decision('capacity', 'upload_cooldown', 429)
    return JSONResponse({'detail': '上游暂时限制新文件上传，请等待后再试。',
                         'code': 'upload_rate_limited'}, status_code=429,
                        headers={'retry-after': str(delay), 'cache-control': 'no-store',
                                 'x-chatshare-upload-state': 'cooldown'})


def _upload_proxy_failed():
    obs.decision('transport', 'upload_proxy_failed', 502)
    return JSONResponse(
        {'detail': '上传连接未能建立，请稍后重试。', 'code': 'upload_proxy_failed'},
        status_code=502,
        headers={'cache-control': 'no-store', 'x-chatshare-upload-state': 'proxy'},
    )


async def _carry_to_blob(request: Request, netloc: str, path: str, gate, settings):
    """把一笔附件的字节转给它在 blob 主机上的真正落点。

    **不带账号凭据**：签名（SAS）就在 query 里，而这一跳是「另一台主机」——
    与沙箱/广告主机同一条规矩（`Gate.public_headers`：不留 Cookie、不留
    Authorization）。body 原样转发，不做任何解码或重写。

    实测（2026-10-16，在容器里用号的出口打同一笔）：PUT 回 201，所以这一跳是通的
    ——不通的是浏览器那一段（跨源 + CORS）。
    """
    url = f"https://{netloc}/{path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    parts = urlsplit(url)
    if parts.hostname != netloc or parts.port is not None or parts.username is not None or parts.fragment:
        return Response(status_code=403)
    began = time.monotonic()
    body = await request.body()
    upload_flow.event('received', ms=(time.monotonic()-began)*1000, bytes=len(body),
                      expiry_seconds=upload_flow.expiry_seconds(url))
    headers = gate.public_headers(request.headers, f"https://{netloc}")
    try:
        upstream = await gate.open(method=request.method, url=url, headers=headers,
                                   body=body, learn=False)
    except RequestsError as error:
        if error.code != CurlECode.PROXY:
            raise
        return _upload_proxy_failed()
    status = upstream.status
    pairs = [(name.lower(), value) for name, value in upstream.pairs
             if name.lower() not in RESPONSE_DROP]
    try:
        raw = await _read_bounded(upstream)
    except UnsafeResponse:
        return _unsafe_response()
    upload_flow.event('storage_response', status=status, bytes=len(body),
                      code=upload_flow.storage_code(upstream.header, raw) if status >= 400 else '')
    log.info("carried %s bytes to %s -> %s", len(body), netloc, status)
    if status == 403:
        pairs.append(("x-chatshare-upload-state", "storage"))
    return Response(raw, status_code=status, headers=dict(pairs))


def _not_yours(path: str, seat: str) -> Response:
    """A piece of content that belongs to another seat.

    Answered like the wall answers, because it is the same kind of answer: the
    request is not forwarded, and upstream never learns that somebody asked.
    """
    obs.decision("seat", "resource_not_owned", 403)
    log.warning("seat %s refused %s", seat, obs.route_template(path))
    return Response(
        json.dumps({"detail": "此内容不属于当前席位", "path": path}),
        status_code=403,
        media_type="application/json",
        headers={"x-chatshare-denied": "1"},
    )


def _out_of_quota(path: str, why: str) -> Response:
    """A seat that has spent its share.

    Answered like the wall answers, but as a 429: the request is fine, the
    passenger is out of allowance. The client already understands this status,
    and the account's own throttle uses it too — so from the page's point of
    view a seat running out looks like the account running out, which is what it
    is.
    """
    log.info("quota spent on %s: %s", path, why)
    return Response(
        json.dumps({"detail": why, "path": path}),
        status_code=429,
        media_type="application/json",
        headers={"x-chatshare-denied": "1"},
    )


def _refusable_feature(rest: str, body: bytes) -> str | None:
    """The feature this request is about to spend, when the mirror can tell.

    Two of them, and both are visible *before* anything happens: the upload
    handshake is the upload, and a deep research turn announces itself in its own
    body (measured in the bundle: `connector:connector_openai_deep_research`).
    Everything else upstream caps is decided inside the turn, where the only
    thing left to do is count.
    """
    if rest == "backend-api/files":
        return "file_upload"
    if rest == "backend-api/f/conversation" and quota.DEEP_RESEARCH_HINT.encode() in body:
        return "deep_research"
    return None


def _is_work_send(body: bytes) -> bool:
    """Whether this send is Work, from the three markers the client ships.

    Work and chat share one send path, so the surface is only visible in the
    payload. Measured on the Work surface (2026-11-22): `conversation_origin`
    is `tpp`, `local_function_names` contains `local.continue_in_work`, and the
    model is `gpt-6.2-sol-wm`. Any one is enough; normal chat carries none of
    them, which is what keeps chat unthrottled in this version.

    An unreadable body is chat: failing closed here would throttle a send we
    cannot attribute, and the wall/seat rules above still apply to it.
    """
    try:
        document = json.loads(body)
    except (ValueError, UnicodeDecodeError, TypeError):
        return False
    if not isinstance(document, dict):
        return False
    if document.get("conversation_origin") == "tpp":
        return True
    names = document.get("local_function_names")
    if isinstance(names, list) and "local.continue_in_work" in names:
        return True
    return "sol-wm" in str(document.get("model") or "").lower()


def _work_out_of_quota(retry_after: float) -> Response:
    """A seat that has spent its fixed 20% of a Work usage window.

    The body is the product contract: the Work surface shows this sentence and
    waits `retry_after` seconds before offering another send. Answered here, so
    upstream never sees the request and the account's own quota is not spent.
    """
    seconds = max(0, int(retry_after))
    log.info("work quota spent; retry after %ss", seconds)
    return Response(
        json.dumps({"detail": "本席位额度已用完", "retry_after": seconds}),
        status_code=429,
        media_type="application/json",
        headers={"retry-after": str(seconds), "cache-control": "no-store",
                 "x-chatshare-denied": "1"},
    )


async def _counting(source, seat: str, allowances):
    """Charge the countable features a turn turns out to have used.

    Charged **after** the fact, because there is no earlier moment that knows:
    the tool runs inside the turn and upstream decides whether to run it. The
    passenger is therefore one over their share, once, and the direction is
    towards the account's own limit rather than away from it.
    """
    tail = b""
    seen: set[str] = set()
    async for chunk in source:
        tail = (tail + chunk)[-4096:]
        for feature, mark in quota.COUNT_MARKS.items():
            if feature not in seen and mark in tail:
                seen.add(feature)
                allowances.charge(seat, feature)
        yield chunk


def _send_timeout(body: bytes) -> int:
    """这一发的读超时用哪个数。见上面那两个常数的说明。"""
    try:
        model = str((json.loads(body) or {}).get("model") or "").lower()
    except (ValueError, TypeError):
        model = ""
    if any(hint in model for hint in REASONING_HINTS):
        return REASONING_SEND_TIMEOUT_SECONDS
    return SEND_TIMEOUT_SECONDS


class _Abandoned:
    """被放弃的上游调用。留着引用，等它自己结束——顺手把它关掉。

    不做这件事的后果有两个：Python 会因为「任务被销毁而没取异常」打一串日志，
    而那个连接会一直挂到上游那一侧超时。都不致命，但都该收掉。
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()

    def hold(self, task: asyncio.Task) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.warning("abandoned upstream call ended: %s", type(error).__name__)
            return
        upstream = task.result()
        asyncio.create_task(upstream.close())


_abandoned = _Abandoned()


async def _open_with_deadline(open_it, seconds: int):
    """在 `seconds` 秒内拿到上游响应；拿不到就**不等了**，返回 None。

    ## 为什么是「不等」而不是「取消」

    规格要求「上游一直不出字 → 60 秒后明确报错（推理类 180 秒），不留空白回复」
    （`docs/design-v2/09-testing.md` §84），而这一条换了**四种**做法才走通，
    前三种都被上游客户端挡回来，每一种都有实测：

      1. `asyncio.wait_for(iterator.__anext__(), …)`：到点后又等了整整三秒才放行
         （`wait_for` 超时要等内层取消完成）；
      2. `await upstream.close()`：打不断那次挂着的读取；
      3. 队列 + `Queue.get(timeout=…)`：没机会响——那段停顿发生在 `open()`
         **里面**，流还没建立；
      4. **库里自己的 `timeout=`**：对**流**式请求不生效。实测：一个「先回头、
         然后三字节不发」的服务端，`timeout=1` 照样跑满三秒。

    所以能做成的只有一件事：**不去打断它，只是不再等它**。`asyncio.wait` 与
    `wait_for` 的区别正是这里——前者到点就返回，**不取消**里面那个任务；那个调用
    留在后台自己结束（`_Abandoned` 收尾），而乘客在 60 秒时拿到一个明确的错。

    代价说清楚：那一发**在上游那一侧仍然会跑完**，白烧一次生成。换来的是乘客
    不必对着一个永远不填的气泡等下去。
    """
    opening = asyncio.ensure_future(open_it)
    try:
        done, _ = await asyncio.wait({opening}, timeout=seconds)
    except BaseException:
        _abandoned.hold(opening)
        raise
    if done:
        return opening.result()
    _abandoned.hold(opening)
    return None


async def _releasing(source, slot: str):
    """Pass a stream through and hand the send slot back when it ends.

    The slot has to live exactly as long as the generation does, and the
    generation ends when this stream ends — not when the response headers came
    back, which is milliseconds in. Every way out returns it: upstream closes
    cleanly, upstream fails, or the passenger's browser goes away and the
    generator is closed early.
    """
    try:
        async for chunk in source:
            yield chunk
    finally:
        sends.release(slot)


def _too_many_generations(seat: str, limit: int) -> Response:
    """Answer a third simultaneous generation on one seat.

    Answered like the wall answers, for the same reason: it is not forwarded, so
    upstream never learns somebody asked. The wording tells the passenger what to
    do (wait for one to finish) rather than naming a rule they cannot see.
    """
    log.warning("seat %s refused: %d generations already in flight", seat, limit)
    return Response(
        json.dumps({"detail": f"同一个座位同时只能有 {limit} 条回复在生成，"
                              "等其中一条结束再发。"},
                   ensure_ascii=False),
        status_code=429,
        media_type="application/json",
        headers={"x-chatshare-denied": "1"},
    )


async def _claiming(source, scanner, forget=None):
    """Pass a stream through while watching it for the id upstream just assigned.

    `forget` runs the first time this stream claims something, and it is not an
    optimisation. A claim is the one moment the account's view changes for one
    seat, so whatever that seat was handed from the cache a moment ago is now
    wrong — and the client asks for the sidebar a second or so after the first
    token, which is inside the list's TTL. Measured on the deployed host: a
    passenger sends a message, the conversation is created, and their own sidebar
    does not show it — the answer it got had been cached before the conversation
    existed.
    """
    async for chunk in source:
        before = scanner.claimed
        scanner.feed(chunk)
        if forget is not None and scanner.claimed != before:
            forget()
        yield chunk


def alt_origin(path: str) -> str | None:
    """The other upstream a path belongs to, if any."""
    for prefix, origin in _ALT_UPSTREAMS:
        if path.startswith(prefix):
            return origin
    return None


def _response_headers(upstream, origin: str, runner_site: str = "", screener=None) -> dict[str, str]:
    """Upstream headers -> the headers the browser should see."""
    headers: dict[str, str] = {}
    for name, value in upstream.pairs:
        lowered = name.lower()
        if lowered in RESPONSE_DROP:
            continue
        if lowered == "location":
            value = rewrite.rewrite_text(value, origin)
        elif lowered == "content-security-policy":
            # The policy names hosts the page is allowed to reach, and it allows
            # the deep research sandbox by name (`https://*.web-sandbox.…`).
            # Forwarded untouched it forbids *our* sandbox, which the browser
            # enforces by refusing the frame outright — the request is never even
            # made, so nothing downstream can notice.
            value = rewrite.rewrite_policy(value, origin, runner_site)
        if screener is not None:
            value = screener.scrub(value)
        headers[name] = value
    return headers


async def _buffered_response(request: Request, body: bytes, status_code: int,
                             headers: dict[str, str]) -> Response:
    """一个**完整缓冲**的响应，在写出前按客户端能力压缩。

    只给 `Response(raw, ...)` 用——流式分支（SSE / BYTES）绝不能走这里。
    压缩是 CPU 工作，1.2 MB 的历史会话足以把事件循环卡住几十毫秒，所以丢给
    线程池；`compress.wants()` 负责把明显不值得的请求（小 body、二进制、
    `Accept-Encoding: identity`）挡在池外，避免每个响应都付一次线程跳转。
    """
    # 一个请求可以带多份 `Accept-Encoding`（语义等同逗号拼接）；`.get()` 只取
    # 第一份，会漏掉后面声明的编码。
    accept = ", ".join(request.headers.getlist("accept-encoding"))
    # 206 是**片段**，不是完整表示。给片段换编码会让 `Content-Range` 指向的
    # 是明文区间，而客户端拿到的是压缩字节——范围语义当场错位，所以不碰。
    if status_code == 206 or any(key.lower() == "content-range" for key in headers):
        return Response(body, status_code=status_code, headers=headers)
    if compress.wants(headers, body, accept):
        body, headers = await asyncio.to_thread(
            compress.maybe_compress, headers, body, accept)
    return Response(body, status_code=status_code, headers=headers)


# The account's own session cookie, and it must not travel to the browser.
#
# Measured 2026-10-16, and it closes the whole "chat.chatshare.tv answers 520 in
# Chrome" investigation: the passenger's jar for that host was 10,116 bytes, of
# which `__Secure-next-auth.session-token.0/.1` was 4,740 — and a request whose
# headers exceed roughly 9.5 KB is one Cloudflare answers with **520 before it
# reaches us at all** (bisected with curl: 9,000 bytes fine, 9,500 not). So the
# fault was never the node, the edge, the origin or this process: it was the size
# of what we hand the browser. Only Chrome carries that jar, which is why Safari
# and curl never showed it.
#
# It is dead weight as well as a leak. The mirror keeps the account's own session
# in its jar and stamps it on upstream (`upstream.Gate`), so this copy in the
# browser is read by nothing; and `screen.py` exists precisely so a passenger
# cannot take the account's credentials out of devtools and use them — the access
# token is already a stand-in, and this is the same credential under another name.
# The small next-auth cookies stay: the csrf token and callback url are tens of
# bytes and the frontend's own flow expects them.
_SESSION_COOKIE = "__Secure-next-auth.session-token"

# Runtime cookies remain compatible with sentinel; auth and risk families are server-only.


def _is_session_cookie(name: str) -> bool:
    """裸名字或任意编号的分块（`.0`、`.1`、`.2`…）。

    写死 .0/.1 是漏的：超过 4 KB 的 JWE 按 4096 字节切块，块数由内容长度
    决定。漏掉任何一块，浏览器里就留下账号会话的一部分。
    """
    name = name.lower()
    if name == _SESSION_COOKIE.lower():
        return True
    head, _, tail = name.rpartition(".")
    return head == _SESSION_COOKIE.lower() and tail.isdigit()


def _sensitive_cookie(name: str) -> bool:
    return sensitive_name(name)


def _clear_sensitive_cookies(response: Response, names=()) -> None:
    for name in sorted({_SESSION_COOKIE, _SESSION_COOKIE + ".0", _SESSION_COOKIE + ".1",
                        "cf_clearance", "__cf_bm", "_cfuvid"} | set(names)):
        if _sensitive_cookie(name):
            response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")


def _cookie_name(set_cookie: str) -> str:
    return set_cookie.split("=", 1)[0].strip().lower()


def _attach_set_cookies(response: Response, upstream, screener=None, *, clear_existing=True) -> None:
    seen: set[str] = set()
    for name, value in upstream.pairs:
        if name.lower() != "set-cookie":
            continue
        cookie = value.split("=", 1)[0].strip()
        if _sensitive_cookie(cookie):
            seen.add(cookie)
            continue
        # 审计：浏览器侧的哨兵 SDK 需要部分上游 cookie 才能生成有效 proof。
        # 只删除认证家族（上面那条）；其余照旧下发，否则会把 sentinel 一起打坏
        # （实测 2026-10-18：删掉后所有 API 变成 403）。
        if screener is not None:
            value = screener.scrub(value)
        response.headers.append("set-cookie", domain_stripped(value))
    # And one deletion per session cookie, for the browsers that already have one.
    # Skipping the value is enough for a browser that has never been here — but a
    # passenger who loaded the page *before* this change keeps the 4.7 KB cookie in
    # their jar and goes on being 520'd, with nothing in our logs to explain it.
    # Deleting it also stops us from keeping a copy of the account's session in
    # somebody's browser after the fact, which is the half of this that is not
    # about speed.
    # 删除见过的分块，加上裸名字和常见的头两块（部署前留下的浏览器里
    # 不一定只到 .1）。多删一条没有副作用。
    if clear_existing:
        _clear_sensitive_cookies(response, seen)


def _rewrite_body(raw: bytes, origin: str, is_sandbox: bool, prefix_assets: bool,
                  screener, tools: frozenset[str] | None = None,
                  snippet: str = "", runner_site: str = "",
                  identity_snippet: str = "", binding_snippet: str = "") -> bytes:
    """Decode, rewrite, screen, filter, mark, re-encode. Runs in a worker thread."""
    text = rewrite.rewrite_text(raw.decode("utf-8", "replace"), origin, runner_site)
    if is_sandbox and prefix_assets:
        text = rewrite.prefix_sandbox_assets(text)
    if screener is not None and screener.needs_work(text):
        text = screener.scrub(text)
    if tools is not None:
        text = policy.drop_tools(text, tools)
    if identity_snippet:
        # **最先**：垫片要在页面自己的脚本读到 navigator/screen 之前生效。
        text = identity.inject(text, identity_snippet)
    if binding_snippet:
        text = identity.inject(text, binding_snippet)
    if snippet:
        # Deliberately last: the tag we add is root-relative and must not itself be
        # treated as something upstream wrote.
        text = guard.inject(text, snippet)
    return text.encode("utf-8")


def _identity_script() -> Response:
    """The page environment shim, served from our own namespace.

    Static on purpose: the per-account values travel in the `data-cs-identity`
    attribute of the tag, so this URL contains nothing account-specific and can
    be cached forever. The URL carries a hash of the script, so a change to the
    shim is a different URL.
    """
    return Response(
        identity.SHIM_SCRIPT,
        media_type="application/javascript",
        headers={"cache-control": "public, max-age=31536000, immutable"},
    )


def _guard_script() -> Response:
    """The courtesy layer's own file, out of our own namespace.

    It is served before the whitelist is consulted because it is ours: upstream has
    never heard of this path and there is nothing to forward.
    """
    return Response(
        guard.SCRIPT,
        media_type="application/javascript",
        # Long, and safe to be long: the URL carries a fingerprint of the script
        # and of the label list, so any change to either is a different URL. A
        # short TTL here was a real bug — the page got the new list from the fresh
        # HTML while the browser served the old script from cache, and the result
        # was a control that refused the click but still looked enabled.
        headers={"cache-control": "public, max-age=31536000, immutable"},
    )


# What the runner host is asked for, and all it is asked for: the page, and the
# module the page loads. It is reachable without a pass — the seat cookie is
# host-only and never reaches this subdomain — so everything else is refused
# rather than forwarded, and this name is not a general way to reach that CDN.
_RUNNER_PATHS = ("deployments/dil/", "assets/dil/")
# The content-hashed module directory, as opposed to the entry page.
_RUNNER_MODULE = "assets/dil/"


async def _runner(request: Request, rest: str, gate: Gate, origin: str) -> Response:
    """The reply widget's runner, from its real host, on our subdomain.

    A public file, so nothing of the account goes with it (see
    `Gate.public_headers`) and nothing it sets comes back into the account's jar.

    The one rewrite is the page's own Content-Security-Policy, which permits its
    module from `https://cdn.platform.openai.com/assets/dil/` by name: moved, it
    names us. The two inline scripts carry no official host, so their bytes, and
    the sha256 the policy pins them by, do not change.
    """
    if request.method not in ("GET", "HEAD") or not rest.startswith(_RUNNER_PATHS):
        return Response("not here", status_code=404)
    target = gate.settings.runner_origin
    url = f"{target}/{rest}" + (f"?{request.url.query}" if request.url.query else "")
    upstream = await gate.open(method=request.method, url=url,
                               headers=gate.public_headers(request.headers, target),
                               body=b"", learn=False)
    headers = _response_headers(upstream, origin, gate.settings.runner_site)
    if request.method == "HEAD":
        await upstream.close()
        return Response(b"", status_code=upstream.status, headers=headers)
    raw = await upstream.read()
    if rewrite.rewritable(upstream.header("content-type")) and rewrite.needs_rewrite(raw):
        raw = rewrite.rewrite_text(raw.decode("utf-8", "replace"), origin,
                                   gate.settings.runner_site).encode("utf-8")
    # The module's name carries its own hash, so it can be kept forever; the
    # entry page has to be revalidated. Measured: the module arrives with no
    # `cache-control` at all, so browsers apply heuristic freshness and refetch
    # it — 185 KB, which from a mainland connection without a proxy is the
    # fifteen seconds before the first reply can render.
    headers["cache-control"] = ("public, max-age=31536000, immutable"
                                if rest.startswith(_RUNNER_MODULE) else
                                "public, max-age=300")
    headers["content-length"] = str(len(raw))
    # 运行器的模块是几百 KB 的 JS，重新压回 gzip 是这条路上最划算的一次。
    return await _buffered_response(request, raw, upstream.status, headers)


def _refused(path: str, request: Request) -> Response:
    """The wall. Answered here, so upstream never sees the request at all.

    The log line is not decoration: when upstream ships a feature nobody has
    classified yet, its path turns up here and nowhere else. That is the queue
    for deciding whether it belongs in the whitelist or stays closed.
    """
    obs.decision("policy", "capability_denied", 403)
    log.warning("denied path=%s method=%s", obs.route_template(path), request.method)
    return Response(
        json.dumps({"detail": "此功能未包含在当前套餐", "path": path}),
        status_code=403,
        media_type="application/json",
        headers={"x-chatshare-denied": "1"},
    )


def _pass_of(request: Request) -> str | None:
    """The seat pass, from whichever Cookie header carries it.

    Not `request.cookies`: that reads the first Cookie header only, and a request
    can carry several — HTTP/2 lets a client split its cookies across fields. A
    pass in the second one would read as no pass at all.
    """
    for header in request.headers.getlist("cookie"):
        for part in header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == seats.COOKIE:
                return value
    return None


def _no_account(path: str, request: Request, settings, account_id: str) -> Response:
    """A request whose pass names an account this mirror cannot serve.

    Either the account was never in the pool, or it has been taken out of it —
    `accounts.Accounts.get` answers None for both, and the difference is not
    something a passenger can act on. What they can act on is the same thing as
    for no pass at all: go back to the site and click again.

    Answered rather than served, and that is the point. Falling back to some
    other account would put a passenger on a car they did not buy, looking at a
    conversation list that is not theirs.

    The account id goes in the log because it is the one fact that tells an
    operator what to do about it, and it is an upstream id rather than a secret.
    """
    log.warning("account %s is not in the pool (path=%s)", account_id, path)
    return _no_pass(path, request, settings)


def _no_pass(path: str, request: Request, settings) -> Response:
    """A request with no seat behind it.

    It used to be served as the owner. Measured on 2026-10-14: a clean browser
    opened the public domain to a working composer and the owner's whole
    conversation list. So nothing that reaches the account is served without a
    pass, and upstream never hears that somebody asked.

    A page load is sent to where passes come from: the carpool site's dashboard,
    which sends a stranger on to its login. Anything else is a 401, which is
    what the app already makes of a session that has ended.
    """
    obs.decision("seat", "pass_or_binding_invalid", 401)
    log.info("no pass path=%s method=%s", obs.route_template(path), request.method)
    navigating = request.method in ("GET", "HEAD") and (
        request.headers.get("sec-fetch-mode") == "navigate"
        or "text/html" in request.headers.get("accept", ""))
    if settings.public_benefit:
        # Public benefit goes home to the account directory, which decides
        # whether to hand out another seat. Commercial keeps its access page.
        door = (f"{settings.control_door}/" if settings.control_door
                else f"/{seatpage.PATH}/" if settings.seat_page else "")
    elif settings.authorization_entry:
        door = settings.authorization_entry
    elif settings.seat_page:
        door = f"/{seatpage.PATH}/"
    else:
        door = ""
    if ((settings.managed_sessions or settings.public_benefit) and door
            and re.fullmatch(r'c/[A-Za-z0-9_-]{1,128}', path)):
        door += '?resume=' + path[2:]
    if navigating and door:
        return RedirectResponse(door, status_code=302,
                                headers={"cache-control": "no-store"})
    headers = {"cache-control": "no-store"}
    # `x-chatshare-denied` makes the tab script block the page as "seat expired".
    # Only say so when this request carried a seat pass that failed. A request
    # sent without the cookie says nothing about the tab's seat: the anonymous
    # upstream SPA fetches /_mobile/handoff-assets with credentials omitted, and
    # blocking on it stopped the periodic activity check that carries "account
    # unavailable" to seated tabs. Ported from public mirror-mvp app.py:985-1007.
    if _pass_of(request) is not None:
        headers["x-chatshare-denied"] = "1"
    return Response(
        json.dumps({"detail": "请从 ChatShare 进入聊天", "path": path}),
        status_code=401,
        media_type="application/json",
        headers=headers,
    )


# A small cache for the single response big enough to matter. Measured: the deep
# research widget descriptor is 13.8 MB and byte-identical across requests (same
# sha256), and fetching it is roughly half of the wait before a conversation
# becomes interactive. It is an account-scoped response, so the key includes the
# Authorization header — two accounts never share an entry — and the TTL is short
# enough that a widget update lands within minutes.
#
# Nothing else is cached: every other response is either already handled by the
# browser's own cache (the content-hashed assets, which transfer 0 bytes on a
# warm load) or is live data that must not be replayed.
#
# The second entry is a different problem with the same shape: a rate limit, and
# a hard one. `/backend-api/conversations` is the sidebar's list, and measured on
# this deployment it answers 429 on the **fourth request inside a minute** — three
# native requests twenty seconds apart are fine, the fourth is not, and the page shows
# "请求过于频繁" over everything until the bucket refills. Every seat of the
# account shares that one bucket, so ordinary use of a carpool reaches it, and
# the client retries when it is refused, which is what keeps it refused.
#
# The 2026-10-19 incident showed bursts while cold requests took tens of seconds:
# seat-local caching alone cannot protect an account-wide bucket. A server-only
# screened source snapshot coalesces identical account/query loads, then each
# seat is freshly filtered against its binding. Real successful snapshots may
# be served for up to five minutes on429; cold failures remain explicit429.
# Retry-After (delta or date) governs the account cooldown,60s if absent.
CACHE_TTL_SECONDS = 300
# A page refresh asks for two origin branches, both sharing the measured3/min
# account budget.20s exhausted it at the second refresh. Keep each source fresh
# for90s (>60s rolling window, with margin); query locks/cooldown stay shared as
# before. This is not admission control for arbitrary new query variants.
LIST_TTL_SECONDS = 90
LIST_STALE_SECONDS = 300
LIST_RETRY_SECONDS = 60
_list_locks: WeakValueDictionary = WeakValueDictionary()
LIST_WINDOW_SECONDS = 60
LIST_WINDOW_REQUESTS = 3
# Pool lifetime owns accounting; cache eviction/claim invalidation cannot reset
# it. All query variants/seats/bindings of an account use the same deque.
_list_attempts: WeakKeyDictionary = WeakKeyDictionary()
_conversation_epochs: WeakKeyDictionary = WeakKeyDictionary()
_conversation_writes: WeakKeyDictionary = WeakKeyDictionary()
CONVERSATION_STALE_SECONDS = 60
_CACHE_TTL = {"widget": CACHE_TTL_SECONDS, "list": LIST_TTL_SECONDS, "conversation": 15}
_cache: OrderedDict[tuple[str, str], tuple[float, int, list[tuple[str, str]], bytes]] = OrderedDict()


CACHE_MAX_BYTES = 64 * 1024 * 1024
CACHE_MAX_ENTRIES = 128


def _list_retry_seconds(value: str) -> int:
    """Honor upstream delta-seconds or HTTP-date without reflecting its body."""
    if value.strip().isascii() and value.strip().isdigit():
        try:
            return int(value.strip())
        except ValueError:
            pass
    try:
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError):
        return LIST_RETRY_SECONDS


def _list_cooldown_response(item) -> Response:
    headers = dict(item[2])
    headers["retry-after"] = str(max(0, math.ceil(
        int(headers["retry-after"]) - (time.monotonic() - item[0]))))
    return Response(item[3], status_code=429, headers=headers)


def _prune_cache() -> None:
    now = time.monotonic()
    for key, item in list(_cache.items()):
        ttl = (int(dict(item[2])["retry-after"]) if key[0] in ("list-cooldown", "conversation-cooldown")
               else max(LIST_STALE_SECONDS if key[0] in ("list", "list-source") else 60,
                        _CACHE_TTL.get(key[0], 0)))
        if now - item[0] > ttl:
            _cache.pop(key, None)
    total = sum(len(item[3]) for item in _cache.values())
    while _cache and (len(_cache) > CACHE_MAX_ENTRIES or total > CACHE_MAX_BYTES):
        item = _cache.pop(next(iter(_cache)))
        total -= len(item[3])


async def _bound_stream(source, book, who):
    try:
        async for chunk in source:
            if not book.current(who.seat, who.binding_id):
                return
            yield chunk
    finally:
        await source.aclose()


def _forget_lists(account_id: str, seat: str, *, preserve_lastgood: bool = False) -> None:
    """Drop the cached conversation lists of one (account, seat).

    Every auth variant of that seat goes, not just the header this request would
    have used: the stands-in token the client sends is not something to guess at,
    and a survivor is a stale sidebar — the exact answer this exists to remove.

    Deliberately not the whole cache: the entries are one seat's view of one
    account, and one passenger creating a conversation changes that view for
    exactly one of them.
    """
    identity = f"{account_id}/{seat}"
    for key in [k for k in _cache if k[0] == "list" and (f"|{identity}|" in k[1] or f"|{identity}@" in k[1])]:
        del _cache[key]
    # A new/removed claim changes the account snapshot too. It is never served
    # to a browser directly: every read applies the current binding's ledger.
    for key in [k for k in _cache if k[0] == "list-source" and f"|{account_id}|" in k[1]]:
        if preserve_lastgood:
            # A send makes the source stale, not unsafe: ownership is freshly
            # filtered on every read. Keep real last-good rows for429 recovery,
            # but force revalidation outside cooldown; never renew their age.
            item = _cache[key]
            _cache[key] = (min(item[0], time.monotonic() - LIST_TTL_SECONDS), *item[1:])
        else:
            # Release/revocation retains the stronger purge semantics.
            del _cache[key]


def _history_from_source(item, book, seat, pool, found) -> Response:
    raw = item[3] if getattr(book, "account_wide", False) else isolate.filter_list(item[3], "id", book, seat,
        on_seen=lambda seen: pool.push_titles(found.account_id, found.scope, seen))
    headers = dict(item[2])
    headers["cache-control"] = "no-store"
    headers["content-length"] = str(len(raw))
    return Response(raw, status_code=200, headers=headers)


def _normal_sources(request, pool, found, target):
    """Bounded scan of the existing cache; never trust a filtered seat entry."""
    prefix = f"{request.url.netloc}|pool={id(pool)}|{found.account_id}|"
    sources = []
    for key, item in _cache.items():
        if key[0] != 'list-source' or not key[1].startswith(prefix):
            continue
        shape = history_projection.query(key[1][len(prefix):])
        if shape is not None and not shape.normal and shape.offset == 0:
            if time.monotonic() - item[0] < LIST_STALE_SECONDS:
                sources.append((item, history_projection.normal_page(item[3], target)))
    return sorted(sources, key=lambda entry: entry[0][0], reverse=True)


def _normal_projection(sources, allow_stale, book, seat, pool, found):
    for item, page in sources:
        if page is not None and (allow_stale or time.monotonic() - item[0] < LIST_TTL_SECONDS):
            return _history_from_source((item[0], 200, item[2], page), book, seat, pool, found)
    return None


# 附件的字节放哪儿：握手的 `upload_url` 指向上游自己的 blob 主机，那条 URL 是
# 跨源的、CORS 只放 `chatgpt.com`，所以浏览器 PUT 不出去。我们把那条 URL 搬到
# 自己域上（`/__upload/<原主机>/<原路径与签名>`），由这里转给真正的 blob 主机——
# 与 `bzr.openai.com`、沙箱主机同一个做法（`rewrite`）。
UPLOAD_PREFIX = "__upload/"
# 只允许这几个主机被这样带着走。**这是防开代理的那一道**：路径里带着主机名，
# 没有这个后缀检查，任何主机都能借我们的域做跳板。
UPLOAD_HOST_SUFFIX = ".oaiusercontent.com"
_DNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_DNS_HOST = re.compile(rf"(?=.{{1,253}}$){_DNS_LABEL}(?:\.{_DNS_LABEL})+")


def _blob_target(rest: str) -> tuple[str, str] | None:
    """`__upload/<主机>/<路径>` → (主机, 路径)；不是这种形状就 None。

    路径里出现的主机必须落在 `UPLOAD_HOST_SUFFIX` 里，且不能带端口或用户信息
    ——`a@b.com`、`host:8080` 这类写法都要挡掉。
    """
    if not rest.startswith(UPLOAD_PREFIX):
        return None
    tail = rest[len(UPLOAD_PREFIX):]
    netloc, _, path = tail.partition("/")
    if (not path or not _DNS_HOST.fullmatch(netloc)
            or not netloc.endswith(UPLOAD_HOST_SUFFIX)
            or len(netloc) <= len(UPLOAD_HOST_SUFFIX)):
        return None
    return netloc, path


def _move_upload_url(raw: bytes, our_origin: str, book=None, seat=None) -> bytes:
    """把握手响应里的 `upload_url` 搬到自己域上，其余字段一个字节不动。

    只动这一个字段，理由见 `UPLOAD_PREFIX`：那条 URL 是浏览器接下来要 PUT 的目标，
    而它现在指向上游的 blob 主机（跨源、CORS 不放我们）。路径与 query **原样保留**
    ——query 里是签名，改一个字节就废了。

    看不懂的 body 原样返回：这一层只搬一条 URL，不该顺手改别的形状。
    """
    try:
        doc = json.loads(raw)
    except ValueError:
        return raw
    url = doc.get("upload_url") if isinstance(doc, dict) else None
    if not isinstance(url, str):
        return raw
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.fragment or _blob_target(UPLOAD_PREFIX + parts.netloc + parts.path) is None:
        return raw
    query = f"?{parts.query}" if parts.query else ""
    moved = f"{our_origin}/{UPLOAD_PREFIX}{parts.netloc}/{parts.path.lstrip('/')}{query}"
    log.info("upload url moved onto our origin: %s -> %s", parts.netloc,
             f"{UPLOAD_PREFIX}{parts.netloc}")
    if book is not None:
        book.claim("upload:" + hashlib.sha256(url.encode()).hexdigest()[:48], seat)
    doc["upload_url"] = moved
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()


def _account_generating(pool, account_id: str, conversation_id: str = '') -> bool:
    # Legacy/unknown streams remain conservative. Known streams invalidate only
    # their conversation, not every reader sharing the upstream account.
    if any(account == account_id and (not target or target == conversation_id)
           for account, target in _conversation_writes.get(pool, [])):
        return True
    return any(getattr(task, '_chatshare_account_id', account_id) == account_id
               and (not getattr(task, '_chatshare_conversation_id', '')
                    or task._chatshare_conversation_id == conversation_id)
               for task in pool._public_streams)


def _conversation_target(path, body=b''):
    rule = policy.seat_rule(path)
    if rule is not None and rule.mode == 'item':
        target = policy.seat_content_id(rule, path)
        if re.fullmatch(r'backend-api/conversations?/[A-Za-z0-9_-]+', path):
            return target or ''
    if path not in ('backend-api/f/conversation', 'backend-api/conversation',
                    'backend-api/f/conversation/resume', 'backend-api/stop_conversation', research.CONTROL):
        return ''
    try:
        doc = json.loads(body)
        value = doc.get('conversation_id')
        return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]+', value) else ''
    except (ValueError, AttributeError, TypeError):
        return ''


def _conversation_epoch(pool, account_id, conversation_id):
    epochs = _conversation_epochs.get(pool, {})
    return (epochs.get((account_id, ''), 0), epochs.get((account_id, conversation_id), 0))


def _finished_conversation(raw: bytes) -> bool:
    """Cache terminal text and observed completed attachment-reading transcripts.

    Research/tools/unknown schemas remain live; an incomplete message cannot
    turn a running conversation into a cached success.
    """
    try:
        doc = json.loads(raw)
        if 'mapping' in doc:
            nodes = doc['mapping']
            tip = nodes[doc['current_node']]['message']
            messages = [node.get('message') for node in nodes.values()]
        else:
            # Observed flat schema is ordered, with no section/branch projection.
            # A supplied current_node must agree with the last message.
            messages = doc['messages']
            if not isinstance(messages, list) or not messages or doc.get('sectioned_conversation') is not None:
                return False
            tip = messages[-1]
            if doc.get('current_node') is not None and doc['current_node'] != tip.get('id'):
                return False
        if not (tip['author']['role'] == 'assistant'
                and tip['status'] == 'finished_successfully' and tip['end_turn'] is True):
            return False
        if doc.get('async_status') is not None or tip['content']['content_type'] != 'text':
            return False
        # The file-reading UI leaves historical spinner metadata as 'running'
        # even after every message and the final text answer have terminated.
        # Admit only this observed api_tool/context_stuff transcript, not a
        # generic tool/research history or arbitrary multimodal response.
        attachment = (any(m and m.get('author', {}).get('role') == 'user'
                          and m.get('metadata', {}).get('attachments') for m in messages)
                      and any(m and m.get('author', {}).get('name') == 'api_tool'
                              and m.get('metadata', {}).get('command') == 'context_stuff'
                              for m in messages))
        for message in messages:
            if message is None:
                continue
            role = message['author']['role']
            content_type = message['content']['content_type']
            if role == 'tool':
                command = message.get('metadata', {}).get('command')
                allowed = {('tether_browsing_display', 'spinner'),
                           ('multimodal_text', 'context_stuff'), ('text', None)}
                if (not attachment or message['author'].get('name') != 'api_tool'
                        or (content_type, command) not in allowed
                        or message.get('status') != 'finished_successfully'):
                    return False
            elif role not in ('system', 'user', 'assistant'):
                return False
            elif content_type != 'text':
                if not (attachment and role == 'assistant' and content_type == 'reasoning_recap'
                        and message.get('status') == 'finished_successfully'):
                    return False
            if message.get('status') not in ('finished_successfully', None):
                return False
            if (message.get('metadata', {}).get('is_visually_hidden_from_conversation')
                    and not (role == 'system' and content_type == 'text'
                             and message.get('status') == 'finished_successfully')):
                return False
        return True
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return False


def _cache_key(request: Request, path: str, who: seats.Pass | None) -> tuple[str, str] | None:
    """Which cache a response belongs in, and under which key.

    **The identity belongs in the key, and this is not a detail.** A scoped list
    is filtered on the way *in* to this cache, so the entry holds one seat's view
    of one account. Keyed by URL alone, the next passenger to ask the same
    question is handed the previous one's list — which is the exact leak the
    isolation exists to prevent, arriving through the feature that was added to
    make the page fast. A test caught it; it is recorded here because the next
    cache added will have the same shape.

    It is the **account and the seat together**, now that there are several
    accounts: `seat-1` on one account and `seat-1` on another are two different
    people, and a key holding only the seat name would hand one of them the
    other's sidebar.
    """
    identity = f"{who.account_id}/{who.scope}" if who is not None else "-"
    auth = request.headers.get("authorization", "")
    if path.endswith("ecosystem/widget"):
        return ("widget", f"{path}?{request.url.query}|{identity}|{auth}")
    if path == "backend-api/conversations":
        if request.method != "GET" or who is None:
            return None
        # Browser bearer values are stand-ins, replaced by Gate. They cannot
        # define distinct upstream lists; binding/account/seat still must.
        query = str(request.query_params)
        return ("list", f"{path}?{query}|{identity}|")
    item_rule = policy.seat_rule(path)
    if (request.method == "GET" and who is not None
            and re.fullmatch(r"backend-api/conversations?/[A-Za-z0-9_-]+", path)
            and item_rule is not None and policy.seat_content_id(item_rule, path) is not None):
        return ("conversation", f"{request.url.netloc}|{path}?{request.url.query}|{identity}|")
    return None


@checked_path
@request_lifetime
async def _forward(request: Request, path: str, pool: Pool,
                   passes: bytes) -> Response:
    """One request, from the socket to upstream and back.

    **Everything account-shaped is resolved here, once**, and from the pass —
    never from anything the browser can state. Which account, which seat, which
    ledger, which allowances, which plan: one lookup, and the rest of this
    function only ever talks about that one `Worker`. Before this, all of those
    were process-level, because there was one account and the question "which
    one" had one answer.
    """
    started = time.monotonic()
    settings = pool.template
    origin = public_origin(request, settings)
    borrowed = getattr(request.state, 'support_download_grant', None)
    if borrowed is not None:
        from . import support_download
        if (request.method != 'GET' or settings.public_benefit or not settings.support_download_enabled
                or not support_download.allowed_path(borrowed, path, origin)):
            return Response(status_code=403)

    def current_identity():
        if borrowed is None:
            return seats.read_pass(passes, _pass_of(request), pool.ledger)
        who = borrowed.who
        if time.time() < borrowed.expires and pool.ledger(who.account_id).current(who.seat, who.binding_id):
            return who
        return None

    async def authority_valid(who):
        if borrowed is not None:
            return await support_download.still_active(pool, borrowed)
        return pool._sync is None or await pool._sync.authorize(who)
    # A native file load (a link opened in a new tab, an iframe download) cannot
    # carry the tab-binding header. Public benefit signs that expectation into
    # the URL instead. Strip our own parameter before forwarding or cache
    # keying: upstream must never see it.
    file_binding_values = []
    if settings.public_benefit:
        from urllib.parse import parse_qsl
        file_binding_values = request.query_params.getlist(generated_files.BINDING_PARAM)
        if file_binding_values:
            clean_query = '&'.join(
                part for part in request.url.query.split('&')
                if parse_qsl(part, keep_blank_values=True)
                and parse_qsl(part, keep_blank_values=True)[0][0] != generated_files.BINDING_PARAM)
            request.scope['query_string'] = clean_query.encode()
            for attr in ('_url', '_query_params'):
                if hasattr(request, attr):
                    delattr(request, attr)

    # The wall comes first. A path this plan does not include is answered here,
    # so nothing is opened upstream and no cached entry can serve it later.
    # The method is part of the decision: several account-level paths are
    # readable and must not be writable.
    kind, rest, prefix_assets = route_of(request, settings, path)
    obs.routing(request, kind, path)
    if kind == "deny":
        # A Host that is neither the apex, a label under it, nor the runner.
        # 444 is the edge's answer for the same names; returning it here makes
        # direct-to-app traffic and an entry regression match the edge instead
        # of being served the credential-free sandbox. Nothing upstream opens.
        return Response(status_code=444)
    configured_capability, capability_match = capabilities.lookup(
        settings.capabilities, kind, request.method, rest)
    capability_public = bool(configured_capability and configured_capability.resource_scope == "public")
    if kind == "runner":
        # A public file. It gets the credential-free connection on purpose: the
        # runner host is a CDN and has no business seeing an account's session.
        return await _runner(request, rest, pool.public_gate, origin)
    # Ours, not upstream's, so the whitelist has nothing to say about it: the only
    # path in this process that never opens a connection.
    if kind == "chat" and rest == tab_binding.SCRIPT_PATH:
        return Response(tab_binding.SCRIPT, media_type="application/javascript",
                        headers={"cache-control": "public, max-age=31536000, immutable"})
    if kind == "chat" and rest == guard.SCRIPT_PATH:
        return _guard_script()
    if kind == "chat" and rest == identity.SHIM_PATH:
        return _identity_script()
    # The front door from the carpool site. The ticket is redeemed server-side
    # and the seat comes back on a connection the browser is not part of — the
    # passenger never names their own seat. See `entry`.
    if kind == "chat" and rest.rstrip("/") == entry.PATH:
        if not settings.control_ready:
            return Response("mirror control not configured", status_code=404)
        try:
            who, ends_at = await entry.redeem(
                request.query_params.get("t", ""),
                settings.control_origin, settings.control_key)
        except entry.Rejected:
            return Response(entry.refused(settings.control_door),
                            status_code=400,
                            media_type="text/html; charset=utf-8")
        # The account has to exist before a pass is handed out. A pass for an
        # account this mirror cannot serve is a 60-second-delayed dead end: the
        # passenger would be sent into the chat and refused there instead, which
        # reads as "the chat is broken" rather than "that car is gone".
        entry_worker = await pool.worker(who.account_id)
        if entry_worker is None:
            log.warning("entry refused: account %s is not in the pool", who.account_id)
            return Response(entry.refused(settings.control_door),
                            status_code=400,
                            media_type="text/html; charset=utf-8")
        pool.ledger(who.account_id).bind(who.seat, who.binding_id)
        destination = '/'
        if settings.managed_sessions or settings.public_benefit:
            requested = request.query_params.get('next', '')
            if re.fullmatch(r'/c/[A-Za-z0-9_-]{1,128}', requested):
                scoped = pool.ledger(who.account_id).scoped(who.seat, who.binding_id, account_wide=(entry_worker.policy.account_wide or (settings.public_benefit and entry_worker.policy.public_history)))
                if scoped.owns(requested[3:], who.seat):
                    destination = requested
        response = Response(entry.landed(destination),
                            media_type="text/html; charset=utf-8")
        # Signed, so it cannot be written by hand; dated, so it stops with the
        # entitlement; HttpOnly, because it is not a control the passenger is
        # meant to see or edit. It is the answer the carpool site gave about them.
        value, max_age = seats.issue_pass(passes, who.account_id, who.seat, ends_at,
                                         binding_id=who.binding_id, grant_id=who.grant_id)
        response.set_cookie(seats.COOKIE, value, path="/", samesite="lax",
                            httponly=True, secure=True, max_age=max_age)
        if settings.public_benefit and request.query_params.get('switched') == '1':
            # One-shot notice: this entry landed on a different account than the
            # visitor's last one. Read and deleted by the public site; it carries
            # no identity and is stripped before any upstream request.
            response.set_cookie(SWITCH_NOTICE_COOKIE, '1', path='/', samesite='lax',
                                httponly=False, secure=True, max_age=120)
        _clear_sensitive_cookies(response, request.cookies)
        return response
    # The carpool site telling us a seat changed hands. Server-to-server, under
    # our own namespace, and it never touches upstream.
    #
    # This exists because of something measured on the real deployment: a
    # released seat kept its conversations in the ledger, so the *next* buyer of
    # that seat number would have opened the chat and found a stranger's
    # history. Selling a seat has to forget the previous occupant.
    #
    # The account comes with it: seat numbers are scoped to an account, so
    # "seat-1 changed hands" without one either evicts the wrong car's passenger
    # or evicts nobody.
    if kind == "chat" and rest.rstrip("/") == entry.RELEASE_PATH:
        if request.method != "POST" or not settings.control_ready:
            return Response("not here", status_code=404)
        if not hmac.compare_digest(request.headers.get("x-mirror-internal-key", ""),
                                   settings.control_key):
            log.warning("seat release refused: wrong key")
            return Response("denied", status_code=403)
        body = await request.json()
        seat = seats.valid_seat(str(body.get("seat", "")))
        account_id = seats.valid_account(str(body.get("account_id", "")))
        if seat is None or account_id is None:
            return JSONResponse({"error": "no such seat"}, status_code=400)
        binding_id = str(body.get("binding_id", ""))
        if pool._sync is not None and not re.fullmatch(r"b-[0-9]+", binding_id):
            return JSONResponse({"error": "binding required"}, status_code=400)
        _forget_lists(account_id, seat)
        return JSONResponse({"evicted": pool.ledger(account_id).evict(seat, binding_id)})
    # 读一条旧对话的正文。**只读**，而且只给拥有它的那个席位——见 `reader.py`。
    # 这里放在镜像里的理由只有一个：读它要 bearer，而 bearer 只有这里能刷新。
    if kind == "chat" and rest.rstrip("/") == reader.PATH:
        if request.method != "POST" or not settings.control_ready:
            return Response("not here", status_code=404)
        if not hmac.compare_digest(request.headers.get("x-mirror-internal-key", ""),
                                   settings.control_key):
            log.warning("transcript refused: wrong key")
            return Response("denied", status_code=403)
        body = await request.json()
        seat = seats.valid_seat(str(body.get("seat", "")))
        account_id = seats.valid_account(str(body.get("account_id", "")))
        conv_id = str(body.get("conv_id", ""))
        if seat is None or account_id is None or not conv_id or len(conv_id) > 64:
            return JSONResponse({"error": "bad request"}, status_code=400)
        # **这里不查归属。** 一开始查了，而实测把它推翻了（2026-10-16）：
        # 换号时业务站会通知镜像「放座」，而那次通知的**目的**就是让镜像忘掉
        # 那个席位上的内容（否则下一个坐进来的人看到上一个人的对话）。于是
        # 台账里已经没有这条记录了——镜像**分不清「被清掉了」和「从来不是你的」**，
        # 两次都会答 403。只读历史这一条路于是永远走不通。
        #
        # 归属的**权威记录在业务站**（`conversations.user_id`，换号之后仍然在），
        # 镜像那份只是缓存。所以这条接口按「调用方是业务站」来信任，而业务站
        # 那一侧已经查过「这条对话属于当前登录的这个人」了（`/history/<id>`，
        # 别人的对话在那里当它不存在）。**决定归属的地方只有一个**，不是两个。
        worker = await pool.worker(account_id)
        if worker is None:
            return JSONResponse({"error": "no such account"}, status_code=404)
        try:
            return JSONResponse(await reader.fetch(worker, conv_id))
        except reader.Unreadable as error:
            log.warning("transcript unreadable for %s: %s", conv_id[:8], error)
            return JSONResponse({"error": "unreadable"}, status_code=502)
    # The mock carpool front door. Ours, so the wall has nothing to say about it,
    # and it never touches upstream. Off in production — see `config.seat_page`.
    #
    # It runs on the **template's own account**, which is the only one it can
    # know about: the stand-in exists for walking the isolation on a laptop, and
    # a laptop has the one account. In pool mode it is off (`MIRROR_SEAT_PAGE=0`).
    mock_account = seats.valid_account(settings.account_id or "local")
    pool.ledger(mock_account)
    if kind == "chat" and settings.seat_page and rest.rstrip("/") == seatpage.PATH:
        found = seats.read_pass(passes, _pass_of(request), pool.ledger)
        current = found.seat if found else ""
        mock_worker = await pool.worker(mock_account)
        boards = {}
        if mock_worker is not None:
            boards = {name: await mock_worker.quota.board(name)
                      for name, _ in seatpage.SEATS}
            boards[seats.OWNER] = await mock_worker.quota.board(seats.OWNER)
        return Response(seatpage.page(current, boards),
                        media_type="text/html; charset=utf-8")
    if kind == "chat" and settings.seat_page \
            and rest.startswith(seatpage.SEATS_PATH + "/"):
        wanted = rest[len(seatpage.SEATS_PATH) + 1:]
        if seatpage.is_seat(wanted):
            # A page rather than a redirect: the app's own cache of the account's
            # conversation list has to be cleared before the app boots on the
            # other seat, or the previous seat's sidebar is painted first. See
            # `seatpage.enter`.
            response = Response(seatpage.enter(),
                                media_type="text/html; charset=utf-8")
            # Not HttpOnly on purpose: this is a mock control, and being able to
            # see and clear it from devtools is the point. Signed all the same —
            # the request path only knows one kind of seat cookie.
            value, max_age = seats.issue_pass(
                passes, mock_account, wanted, time.time() + seats.PASS_DAYS * 86400)
            response.set_cookie(seats.COOKIE, value, path="/", samesite="lax",
                                max_age=max_age)
            return response
        return Response("no such seat", status_code=404)

    is_sandbox = kind == "sandbox"
    # The upstream's static bundle is served without a pass, and that is a
    # measured decision rather than a hole: a pass cookie makes the response
    # uncacheable at the edge, so Cloudflare fetched all 4.4 MB of it from this
    # machine on every page load (`cf-cache-status: MISS` on all 17 files,
    # 7.4 seconds serially — the bulk of "entering the chat takes 3-4 seconds").
    # The files are the upstream's own, the names are content hashes, and the
    # bytes are identical for every seat, so there is nothing here to protect.
    # See `policy.PUBLIC_ASSETS`.
    is_static = not is_sandbox and kind == "chat" \
        and rest.startswith(policy.PUBLIC_ASSETS)
    # Who is asking. Before the wall, so somebody without a seat learns nothing
    # from this process — not even which paths it would have refused.
    #
    # The sandbox is exempt: it is served at `<label>.<our host>`, a different
    # host that never receives this cookie, it carries no account authorization,
    # and what comes back from it is the deep research widget's own code.
    found = None
    if not (is_sandbox or is_static or capability_public):
        candidate = borrowed.who if borrowed is not None else seats.read_pass(passes, _pass_of(request))
        if candidate is not None:
            if obs.CURRENT.get() is not None:
                obs.CURRENT.get().account = candidate.account_id
                obs.CURRENT.get().seat = candidate.seat
            if settings.public_benefit:
                expected = request.headers.get(tab_binding.HEADER)
                if file_binding_values:
                    # A signed file link is the expectation for a load that
                    # cannot send the header. Verify it against this exact URL
                    # and this pass before it counts as binding evidence.
                    valid_file_binding = (
                        len(file_binding_values) == 1
                        and request.method in ('GET', 'HEAD')
                        and generated_files.verify_binding(
                            origin + request.url.path + ('?' + request.url.query if request.url.query else ''),
                            origin, file_binding_values[0], passes, candidate))
                    if not valid_file_binding:
                        obs.decision('file', 'file_binding_invalid', 409)
                        return JSONResponse({'error': 'file_link_expired',
                            'message': '文件入口已过期或席位已变化，请从当前账号的对话中重新打开文件。'},
                            status_code=409, headers={'cache-control': 'no-store'})
                    if expected is None:
                        expected = tab_binding.binding(passes, candidate)
                # No header is not a bypass for writes. Legacy documents must reload.
                required = request.method not in ('GET', 'HEAD', 'OPTIONS') or (
                    request.headers.get('sec-fetch-dest') == 'empty') or rest == tab_binding.CHECK_PATH
                if required and not expected:
                    obs.decision('seat', 'document_binding_missing', 409)
                    return JSONResponse({'error': 'document_upgrade_required',
                        'message': '页面版本已更新。请先复制未发送草稿，再刷新当前页面以继续查看任务；不要重复提交。此拒绝不会取消已开始的任务或删除历史。'},
                        status_code=409, headers={'cache-control': 'no-store', 'x-chatshare-document-upgrade': '1'})
                if expected is not None and expected != tab_binding.binding(passes, candidate):
                    obs.decision('seat', 'document_binding_changed', 409)
                    return JSONResponse({'error': 'seat_changed', 'message': '席位已切换，请保留草稿并回公益首页重新进入。'},
                        status_code=409, headers={'cache-control': 'no-store', 'x-chatshare-seat-changed': '1'})
            elif settings.managed_sessions and borrowed is None:
                expected = request.headers.get(tab_binding.HEADER)
                # No header is not a bypass for writes. Legacy documents must reload.
                required = request.method not in ('GET', 'HEAD', 'OPTIONS') or (
                    request.headers.get('sec-fetch-dest') == 'empty') or rest == tab_binding.CHECK_PATH
                if required and not expected:
                    obs.decision('seat', 'document_binding_missing', 409)
                    return JSONResponse({'error': 'document_upgrade_required',
                        'message': '页面版本已更新。请先复制未发送草稿，再刷新当前页面以继续查看任务；不要重复提交。此拒绝不会取消已开始的任务或删除历史。'},
                        status_code=409, headers={'cache-control': 'no-store', 'x-chatshare-document-upgrade': '1'})
                if expected is not None and expected != tab_binding.binding(passes, candidate):
                    obs.decision('seat', 'document_binding_changed', 409)
                    return JSONResponse({'error': 'seat_changed', 'message': '席位已切换，请保留草稿并重新获取使用授权。'},
                        status_code=409, headers={'cache-control': 'no-store', 'x-chatshare-seat-changed': '1'})
            try:
                await pool._hydrate(candidate.account_id)
                if not await authority_valid(candidate):
                    return _no_pass(rest, request, settings)
            except RuntimeError:
                return JSONResponse({"error": "authorization_unavailable"}, status_code=503)
            found = current_identity()
            if (settings.managed_sessions or settings.public_benefit) and pool._sync is not None:
                request.state.public_authorized = found
    if not is_sandbox and not is_static and not capability_public and found is None:
        return _no_pass(rest, request, settings)

    if found is not None and request_resources.get() is not None:
        expiry = borrowed.expires if borrowed is not None else seats.deadline(passes, _pass_of(request))
        if expiry is None:
            return JSONResponse({"error":"authorization_expired"}, status_code=403)
        request_resources.get().expires_at = expiry

    if found is not None and obs.CURRENT.get() is not None:
        obs.CURRENT.get().account = found.account_id
        obs.CURRENT.get().seat = found.seat

    if ((settings.managed_sessions or settings.public_benefit)
            and kind == 'chat' and found is not None
            and rest.rstrip('/') in ('auth/login', 'auth/logout')
            and request.method in ('GET', 'HEAD')):
        # Validated seat first: this is a local recovery page, not an upstream
        # auth allowlist exception. No auto-redirect loop or browser data reset.
        # `auth/logout` covers the SPA's own sign-out route too, so a passenger
        # never lands on the official signed-out shell. Ported from public
        # mirror-mvp app.py:1654-1660.
        home = (settings.control_door or settings.authorization_entry
                if settings.public_benefit else settings.authorization_entry)
        return Response(entry.auth_recovery(home),
                        media_type='text/html', headers={'cache-control': 'no-store',
                        'content-security-policy': "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
                        'referrer-policy': 'no-referrer'})

    if ((settings.managed_sessions or settings.public_benefit) and kind == 'chat'
            and rest == tab_binding.CHECK_PATH and found is not None):
        if request.method not in ('GET', 'POST'):
            return Response(status_code=405, headers={'allow': 'GET, POST'})
        if request.method == 'POST' and request.headers.get('origin') != public_origin(request, settings):
            return Response(status_code=403)
        headers = {'cache-control': 'no-store'}
        if pool._sync is not None:
            try:
                state = await pool._sync.activity(found, touch=request.method == 'POST')
            except RuntimeError:
                return JSONResponse({'error': 'activity_unavailable'}, status_code=503, headers=headers)
            if state is None:
                return _no_pass(rest, request, settings)
            headers.update({'x-chatshare-idle-seconds': str(state['idle_seconds']),
                            'x-chatshare-running': '1' if state['running'] else '0',
                            'x-chatshare-task-recovery': state.get('recovery', '')})
            if settings.public_benefit:
                # Public status: the tab script renders account health and the
                # remaining lease from these headers. Commercial does not.
                if state.get('account_unavailable') is True:
                    headers['x-chatshare-account-unavailable'] = '1'
                if state.get('account_name'):
                    from urllib.parse import quote
                    headers['x-chatshare-account-name'] = quote(state['account_name'], safe='')
                if state.get('quota'):
                    headers['x-chatshare-quota'] = json.dumps(state['quota'], separators=(',', ':'))
        task_id = request.query_params.get('task_id')
        if task_id is not None:
            if request.method != 'GET' or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', task_id):
                return Response(status_code=400, headers=headers)
            from . import task_status
            return JSONResponse(task_status.snapshot(pool, task_id, found), headers=headers)
        return Response(status_code=204, headers=headers)

    if kind == "chat" and not configured_capability and not any(p.match(rest, request.method) for p in [*policy.PLANS.values(), *(policy.for_account(plan, "exclusive") for plan in policy.PLANS)]):
        return _refused(rest, request)
    request_policy = policy.FREE
    if found is not None and not is_static and not is_sandbox and not capability_public:
        account = await pool.accounts.get(found.account_id)
        if account is None:
            return _no_account(rest, request, settings, found.account_id)
        request_policy = policy.for_account(account.plan, account.pool_policy)
    commercial_library = (kind == 'chat' and settings.managed_sessions and not settings.public_benefit
                          and found is not None and not request_policy.account_wide)
    if commercial_library and rest.rstrip('/') in ('library', 'library.data'):
        return _refused(rest, request)
    library_download = commercial_library and generated_files.library_file(rest)
    if library_download and (request.method not in ('GET', 'HEAD') or request.url.query):
        return _refused(rest, request)
    if kind == "chat" and not configured_capability and request_policy.match(rest, request.method) is None:
        return _refused(rest, request)
    # The sandbox origin hosts one public application (the deep research
    # widget), declared by origin in `capabilities.PUBLIC_FAMILIES`. It owns its
    # whole surface there — page, bundle, connector round trip — and none of it
    # is account-scoped. This is not a path-prefix grant: the declaration is the
    # routed origin, so an undeclared origin still fails closed above.
    if is_sandbox and not configured_capability and capabilities.public_family(kind) is None:
        return _refused(rest, request)
    # Authorize before worker initialization: prime/token refresh also go upstream.
    body = b'' if rest.startswith(UPLOAD_PREFIX) else await request.body()
    if not policy.authorize_preferences(rest, request.method, request.query_params, body):
        return _refused(rest, request)
    preliminary_book = None
    if configured_capability and not configured_capability.authorize(
            capability_match, request.query_params, body,
            None if capability_public else (pool.ledger(found.account_id).scoped(found.seat, found.binding_id, account_wide=(request_policy.account_wide or (settings.public_benefit and request_policy.public_history))) if found else None),
            None if capability_public else (found.seat if found else None)):
        return _refused(rest, request)
    if found is not None:
        preliminary_book = pool.ledger(found.account_id).scoped(found.seat, found.binding_id, account_wide=(request_policy.account_wide or (settings.public_benefit and request_policy.public_history)))
        if ((settings.managed_sessions or settings.public_benefit)
                and request.method in ('GET', 'HEAD')
                and re.fullmatch(r'c/[A-Za-z0-9_-]{1,128}', rest)
                and not preliminary_book.owns(rest[2:], found.seat)):
            return _no_pass(rest, request, settings)
        if not policy.authorize_share(rest, request.method, body, preliminary_book, found.seat):
            return _refused(rest, request)
        if not policy.authorize_stop(rest, request.method, request.query_params, body, preliminary_book, found.seat):
            return _refused(rest, request)
        try:
            if not request_policy.account_wide and not research.authorize(preliminary_book, found.seat, rest, request.method, request.query_params, body):
                return _refused(rest, request)
            referenced = policy.resources_in(rest, request.query_params, body)
        except ValueError as error:
            log.warning("unreadable references on %s: %s", rest, error)
            return _not_yours(rest, found.seat)
        if (settings.public_benefit and found.seat != seats.OWNER
                and rest.rstrip('/') == 'backend-api/estuary/content'
                and not all(preliminary_book.knows(resource, found.seat)
                            for resource in referenced)):
            # A signed storage id is account-local evidence. A passenger seat
            # may consume only what this account actually observed; otherwise a
            # shared account becomes a way to read any leaked file id.
            return _not_yours(rest, found.seat)
        if not policy.authorize_resources(preliminary_book, found.seat, referenced):
            log.warning("resources refused on %s: %s", rest,
                        sorted(r[:14] for r in referenced))
            return _not_yours(rest, found.seat)
        if rest.startswith(UPLOAD_PREFIX):
            blob = _blob_target(rest)
            if blob is None:
                return _refused(rest, request)
            target = f"https://{blob[0]}/{blob[1]}" + (f"?{request.url.query}" if request.url.query else "")
            resource = "upload:" + hashlib.sha256(target.encode()).hexdigest()[:48]
            if not preliminary_book.owns(resource, found.seat):
                return _not_yours(rest, found.seat)

    # Which account serves this. Sandbox requests are not account-scoped — see
    # below, where they are fetched on the credential-free connection — so they
    # take the template's gate and never reach a `Worker`.
    if is_sandbox or is_static or capability_public:
        # Static files take the credential-free connection for the same reason
        # the sandbox does: there is no seat whose credentials to use, and these
        # bodies are public upstream anyway.
        gate = pool.public_gate
        chosen = policy.FREE
        book = pool.ledger(mock_account)
        seat = None
        screener = None
        allowances = None
    else:
        worker = await pool.worker(found.account_id)
        if worker is None:
            return _no_account(rest, request, settings, found.account_id)
        # Hydration may have restored revocations. Never authorize on its old state.
        checked = current_identity()
        if checked != found or (pool._sync is not None and not found.binding_id):
            return _no_pass(rest, request, settings)
        gate, chosen, seat = worker.gate, worker.policy, found.seat
        book = worker.ledger.scoped(found.seat, found.binding_id, account_wide=(chosen.account_wide or (settings.public_benefit and chosen.public_history)))
        screener, allowances = worker.screener, worker.quota
    usage_scope = found.scope if found is not None else seat
    if kind == "chat" and not configured_capability and chosen.match(rest, request.method) is None:
        return _refused(rest, request)

    # Seat isolation. The wall above decided whether this plan may reach the
    # path at all; this decides whose content comes back from it. The owner seat
    # is exempt by construction — it is the account's own seat, and every
    # unclaimed thing already belongs to it.
    rule = None if (is_sandbox or is_static or capability_public) else policy.seat_rule(rest)
    if chosen.account_wide and rule is not None and rule.mode != "claim":
        rule = None
    if rule is not None and rule.mode == "item":
        content_id = policy.seat_content_id(rule, rest)
        if content_id is not None and not book.owns(content_id, seat):
            return _not_yours(rest, seat)

    body = b'' if rest.startswith(UPLOAD_PREFIX) else await request.body()
    if seat is not None:
        try:
            resources = policy.resources_in(rest, request.query_params, body)
        except ValueError as error:
            log.warning("unreadable references on %s: %s", rest, error)
            return _not_yours(rest, seat)
        if not policy.authorize_resources(book, seat, resources):
            log.warning("resources refused on %s: %s", rest,
                        sorted(r[:14] for r in resources))
            return _not_yours(rest, seat)

    from . import sidebar
    scoped_sidebar = (kind == 'chat' and found is not None and found.binding_id
                      and settings.managed_sessions and not settings.public_benefit
                      and not book.account_wide and seat != seats.OWNER)
    sidebar_detail = (sidebar.DETAIL.fullmatch(rest) if scoped_sidebar and
                      request.method == 'GET' and
                      rule is not None and rule.mode == 'item' else None)
    if scoped_sidebar and rule is not None and rule.mode == 'list' and rest == 'backend-api/conversations' and request.method == 'GET':
        spec = sidebar.query(request.url.query)
        if spec is not None:
            request.state.sidebar_projection = (found, book, spec)

    # Known mutations invalidate only the affected conversation. Unknown writes
    # keep the conservative account epoch, including GETs already in flight.
    conversation_id = _conversation_target(rest, body)
    mutation = None
    new_conversation = False
    if request.method == 'POST' and rest in ('backend-api/f/conversation', 'backend-api/conversation'):
        try:
            payload = json.loads(body)
            new_conversation = (payload.get('action') == 'next'
                and payload.get('conversation_id') is None and isinstance(payload.get('messages'), list))
        except (ValueError, AttributeError, TypeError):
            pass
    # A proven creation cannot mutate an existing conversation. Use a unique
    # internal marker until the upstream assigns its actual conversation ID.
    mutation_target = conversation_id or (object() if new_conversation else '')
    # POST init reads model/limit initialization; it does not edit history.
    # The four Work reads are here for the same reason: upstream spells them as
    # POSTs but they only report or carry account state, so treating them as
    # mutations evicted a completed history read and turned the next list read
    # into an upstream 429 (measured in `test_attachment_history_cache`).
    readonly_init = request.method == 'POST' and rest in (
        'backend-api/conversation/init',
        'backend-api/sentinel/chat-requirements/prepare',
        'backend-api/sentinel/chat-requirements/finalize',
        'ces/v1/rgstr', 'ces/statsc/flush',
        'backend-api/tpp/default-tab-recommendation',
        'backend-api/wham/onboarding/web/tiles',
        'backend-api/settings/announcement_viewed',
        'backend-api/amphora/clear_settings_cache',
    )
    if found is not None and request.method not in ('GET', 'HEAD', 'OPTIONS') and not readonly_init:
        epochs = _conversation_epochs.setdefault(pool, {})
        epoch_target = (found.account_id, conversation_id)
        if not new_conversation:
            epochs[epoch_target] = epochs.get(epoch_target, 0) + 1
        if len(epochs) > 4096:
            # Bound metadata without allowing old cache epochs to collide.
            accounts = {account for account, _ in epochs}
            epochs.update({(account, ''): epochs.get((account, ''), 0) + 1 for account in accounts})
            for old in [entry for entry in epochs if entry[1]]:
                del epochs[old]
        if conversation_id or rest in ('backend-api/f/conversation', 'backend-api/conversation'):
            writes = _conversation_writes.setdefault(pool, [])
            mutation = [found.account_id, mutation_target]
            writes.append(mutation)
            def release_mutation():
                writes[:] = [entry for entry in writes if entry is not mutation]
            request_resources.get().releases.append(release_mutation)
    key = _cache_key(request, path, found)
    cooldown_key = None
    source_key = None
    if key is not None and key[0] == "list":
        key = (key[0], key[1] + f"|pool={id(pool)}")
        source_key = ("list-source", f"{request.url.netloc}|pool={id(pool)}|{found.account_id}|{request.url.query}")
        # Hold until request cleanup (including exceptions/cancellation). A
        # slow cold miss must not let every React retry open another request.
        lock = _list_locks.setdefault(source_key, asyncio.Lock())
        await lock.acquire()
        request_resources.get().releases.append(lock.release)
        if found is not None and not pool.ledger(found.account_id).current(found.seat, found.binding_id):
            return _no_pass(rest, request, settings)
        cooldown_key = ("list-cooldown", f"{id(pool)}|{found.account_id if found else '-'}")
    if key is not None and key[0] == "conversation":
        epoch = _conversation_epoch(pool, found.account_id, conversation_id)
        key = (key[0], key[1] + f"|pool={id(pool)}|epoch={epoch}")
        lock = _list_locks.setdefault(key, asyncio.Lock())
        await lock.acquire()
        request_resources.get().releases.append(lock.release)
        if not pool.ledger(found.account_id).current(found.seat, found.binding_id):
            return _no_pass(rest, request, settings)
        if not book.owns(policy.seat_content_id(policy.seat_rule(rest), rest), seat):
            return _not_yours(rest, seat)
        if epoch != _conversation_epoch(pool, found.account_id, conversation_id):
            key = None  # A mutation happened while waiting; never use that snapshot.
        cooldown_key = ("conversation-cooldown", f"{id(pool)}|{found.account_id}")
    if key is not None and key[0] == 'conversation' and _account_generating(pool, found.account_id, conversation_id):
        key = None  # Never serve/store a historical tip while generation streams live.
    stale_seconds = CONVERSATION_STALE_SECONDS if key and key[0] == 'conversation' else LIST_STALE_SECONDS
    _prune_cache()
    hit = _cache.get(key) if key is not None else None
    source_hit = _cache.get(source_key) if source_key else None
    if hit and (found is None or pool.ledger(found.account_id).current(found.seat, found.binding_id)) and time.monotonic() - hit[0] < _CACHE_TTL[key[0]]:
        _cache.move_to_end(key)
        return await _buffered_response(request, hit[3], hit[1], dict(hit[2]))
    if source_hit and time.monotonic() - source_hit[0] < LIST_TTL_SECONDS:
        return _history_from_source(source_hit, book, seat, pool, found)
    from . import history_cooldown
    shared_wait = history_cooldown.remaining(gate) if cooldown_key else 0
    if shared_wait:
        shared_headers = [('content-type', 'application/json'), ('cache-control', 'no-store'),
                          ('retry-after', str(shared_wait))]
        if cooldown_key[0] == 'conversation-cooldown':
            shared_headers.append(('x-chatshare-history-cooldown', '1'))
        _cache[cooldown_key] = (time.monotonic(), 429, shared_headers,
            b'{"detail":"History temporarily rate limited","code":"history_rate_limited"}')
    cooldown = _cache.get(cooldown_key) if cooldown_key else None
    projection_query = history_projection.query(request.url.query) if source_key else None
    if projection_query is not None and projection_query.normal:
        now = time.monotonic()
        recent = _list_attempts.get(pool, {}).get(found.account_id, ())
        budget_full = sum(now - at < LIST_WINDOW_SECONDS for at in recent) >= LIST_WINDOW_REQUESTS
        cooling = bool(cooldown and now - cooldown[0] < int(dict(cooldown[2])['retry-after']))
        sources = _normal_sources(request, pool, found, projection_query)
        projected = _normal_projection(sources, cooling or budget_full, book, seat, pool, found)
        if projected is not None:
            return projected
        # A recent unproven source (large account/unknown schema) is evidence
        # NOT to probe repeatedly. Preserve its native normal path for300s.
        unproven = any(page is None for _, page in sources)
        if not unproven:
            # One canonical no-origin read, through the same handler's auth,
            # source lock, admission, cooldown and screening. Not a new cache.
            scope = dict(request.scope)
            scope['query_string'] = projection_query.source_query().encode('ascii')
            scope.pop('raw_path', None)
            pending_body = True
            async def probe_receive():
                nonlocal pending_body
                if pending_body:
                    pending_body = False
                    return {'type': 'http.request', 'body': body, 'more_body': False}
                return await request.receive()
            probe = await _forward(Request(scope, probe_receive), path, pool, passes)
            if probe.status_code in (401, 403, 499, 503):
                return probe
            if current_identity() != found:
                return _no_pass(rest, request, settings)
            sources = _normal_sources(request, pool, found, projection_query)
            now = time.monotonic()
            recent = _list_attempts.get(pool, {}).get(found.account_id, ())
            budget_full = sum(now - at < LIST_WINDOW_SECONDS for at in recent) >= LIST_WINDOW_REQUESTS
            cooldown = _cache.get(cooldown_key)
            cooling = bool(cooldown and now - cooldown[0] < int(dict(cooldown[2])['retry-after']))
            projected = _normal_projection(sources, cooling or budget_full, book, seat, pool, found)
            if projected is not None:
                return projected
            cooldown = _cache.get(cooldown_key)
    if cooldown and time.monotonic() - cooldown[0] < int(dict(cooldown[2])["retry-after"]):
        if hit is not None and time.monotonic() - hit[0] < stale_seconds:
            return await _buffered_response(request, hit[3], hit[1], dict(hit[2]))
        if source_hit and time.monotonic() - source_hit[0] < LIST_STALE_SECONDS:
            return _history_from_source(source_hit, book, seat, pool, found)
        return _list_cooldown_response(cooldown)

    # **附件的字节**：`/__upload/<blob 主机>/<路径与签名>` 是握手那条 URL 搬过来
    # 之后的形状（见 `_move_upload_url`）。它由**独立的一条路**转发——不属于
    # `target_origin` 那一套：
    #   * 目标是路径里写着的那个主机，不是号的 upstream；
    #   * 不带账号凭据（签名在 query 里），headers 用 `public_headers`（同一个
    #     「另一个主机」的规矩）；
    #   * 走过去的那份 body 是**二进制**，绝不能解码/重写。
    if rest.startswith(UPLOAD_PREFIX):
        blob = _blob_target(rest)
        if blob is None:
            # 形状不对就**当场拒**，不让它漏到普通流程里去：`__upload/` 是保留前缀，
            # 一个不合法的主机名被当成普通路径转发，会变成一笔谁也看不懂的上游请求。
            log.warning("malformed upload carrier: %s", rest[:80])
            return _refused(rest, request)
        target = f"https://{blob[0]}/{blob[1]}" + (f"?{request.url.query}" if request.url.query else "")
        resource = "upload:" + hashlib.sha256(target.encode()).hexdigest()[:48]
        if not book.owns(resource, seat):
            return _not_yours(rest, seat)
        if not (settings.managed_sessions or settings.public_benefit):
            return await _carry_to_blob(request, blob[0], blob[1], gate, settings)
        import secrets
        task_id = secrets.token_urlsafe(24)
        task_client = public_tasks.TaskClient(pool._sync)
        task_client.continuation = True  # Already-owned signed upload target.
        # Drain/cache the body before polling disconnect: an ASGI receive probe
        # before this point can consume a request-body frame.
        receive_began = time.monotonic()
        received = await request.body()
        upload_flow.event('body_received', ms=(time.monotonic()-receive_began)*1000, bytes=len(received))
        try:
            lease_id = await upload_admission.start_upload(
                task_client, found, task_id, disconnected=request.is_disconnected)
        except upload_admission.Disconnected:
            return Response(status_code=499)
        except public_tasks.Draining:
            return JSONResponse({'detail': '服务正在更新，请稍后发起新任务。'}, status_code=503, headers={'Retry-After': '30'})
        except public_tasks.Busy:
            obs.decision('capacity', 'upload_admission_timeout', 429)
            return JSONResponse({'detail': '账号正在处理其他任务，请稍后再试。'}, status_code=429)
        except public_tasks.Denied as exc:
            # 席位/额度结束是正常业务结局，不是镜像故障（与 429 同理）。
            return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
        from . import task_execution
        task_execution.register(pool, task_id, 'upload', request_resources.get())
        try:
            pool._public_transfers.begin(lease_id, task_id)
            response = await _carry_to_blob(request, blob[0], blob[1], gate, settings)
        except PoolAcquireTimeout:
            pool._public_transfers.finish(lease_id, task_id, 'failed', task_client.finish)
            return _upload_busy()
        except BaseException:
            # This task is only the byte transfer, not asynchronous processing.
            # The following processing request owns its own durable task.
            pool._public_transfers.finish(lease_id, task_id, 'failed', task_client.finish)
            raise
        pool._public_transfers.finish(lease_id, task_id,
            'completed' if response.status_code < 400 else 'failed', task_client.finish)
        return response

    target_origin = alt_origin(rest) if not is_sandbox else None
    if target_origin is None:
        # Both of these are the same for every account — they are upstream's
        # names, not the account's — so they come off the template rather than
        # off whichever `Worker` happened to serve this request.
        target_origin = settings.sandbox_origin if is_sandbox else settings.upstream_origin

    # The browser holds only a stand-in token. The real one is stamped on here,
    # and only for the account's own upstream — never for the sandbox host or
    # an alternate host (`bzr.openai.com`), which has no business seeing the
    # account's credentials.
    account_target = target_origin == settings.upstream_origin and not (is_sandbox or is_static or capability_public)
    authorization = None
    if kind == "chat" and account_target:
        token = await gate.access_token()
        if token:
            authorization = f"Bearer {token}"

    url = f"{target_origin}/{rest}"
    if request.url.query:
        url = f"{url}?{request.url.query}"

    body = await request.body()
    if (body and not is_sandbox
            and _textual(request.headers.get("content-type", ""))
            # **发送体整体跳过。** prompt 在 messages 里，而 restore 是对整段
            # 文本做域名替换：乘客话里恰好出现沙箱地址时，prompt 会被改写，
            # 违背「乘客只贡献 prompt、内容不变」。其他文本体（url_safe 等）
            # 仍然需要反向映射。
            and rest != SEND_PATH):
        # Bodies travel the other way, so the sandbox host is mapped back to the
        # real one before it goes upstream — see restore_sandbox_origin.
        #
        # Only text bodies: the mapping is a decode/re-encode, and running it over
        # a multipart upload would quietly corrupt the bytes inside it.
        body = rewrite.restore_sandbox_origin(
            body.decode("utf-8", "replace"), origin, settings.runner_site
        ).encode("utf-8")
    # 一条发送里乘客只贡献 prompt。时区、屏幕、窗口这些「这个客户端」的字段
    # 换成账号的固定值（见 `identity.py`）：上游看到的应该是一台机器，而不是
    # 每个乘客自己的浏览器。`messages` / `conversation_id` 一个字节都不动。
    #
    # **只有带 `client` 元数据的槽位号走这里**；没有 VM 的号保持原样。
    if (not is_sandbox and request.method == "POST" and rest == SEND_PATH
            and gate.settings.client is not None):
        body = identity.normalize_send_body(body, gate.settings.client)

    # 发送体引用了别人的会话：**在上游调用和额度扣减之前**就拒。
    # 只看 URL 的那条隔离规则看不到 body 里的 id。
    if (not is_sandbox and seat is not None and request.method == "POST"
            and rest == SEND_PATH):
        foreign = foreign_conversation_id(body, book, seat)
        if foreign:
            log.warning("seat %s refused send into another seat's conversation",
                        seat)
            return _not_yours(rest, seat)

    # The allowance is checked before the request leaves, so a seat that is out
    # never spends a thing upstream does not know it is spending.
    if (not is_sandbox and allowances is not None
            and not (settings.managed_sessions or settings.public_benefit)):
        feature = _refusable_feature(rest, body)
        if feature is not None:
            why = await allowances.spend(usage_scope, feature)
            if why:
                return _out_of_quota(rest, why)

    # Work's rolling-window quota is its own rule, outside `quota_off` (which
    # is the debug switch for the feature split above). Only the Work surface
    # is throttled; chat carries none of the markers and is untouched.
    work_send = (not is_sandbox and not settings.public_benefit
                 and allowances is not None and seat is not None
                 and request.method == "POST" and rest == SEND_PATH
                 and _is_work_send(body))
    if work_send:
        over = await allowances.work_check(usage_scope)
        if over is not None:
            _, retry_after = over
            return _work_out_of_quota(retry_after)

    headers = gate.outbound_headers(
        request.headers, request.method, target_origin, authorization,
        # An alternate upstream is reached through us, but the browser that
        # really talks to it is on the official origin — and that host checks.
        claim_origin=None if is_sandbox else settings.upstream_origin,
        # Cookie / Authorization / client-identity headers only for the
        # account's own upstream; an alternate host gets none of them.
        credentials=account_target,
    )

    if rest.startswith("v1/initialize"):
        log.info("statsig out headers=%s origin=%r referer=%r ct=%r body=%d",
                 sorted(k.lower() for k in headers), (headers.get("Origin") or "")[:40],
                 (headers.get("Referer") or "")[:40],
                 (headers.get("Content-Type") or headers.get("content-type") or "")[:40],
                 len(body))

    if kind == "chat" and rest == "":
        # 一次会话一行，记的是**我们往上游发了什么形状的东西**。
        # 存在理由是 2026-10-15 那次：号池里的号一切正常（拿同一份凭据手工
        # 取文档拿到的是登录态），而浏览器拿到的是**匿名页**——乘客能发消息、
        # 回得还快，因为那是上游的匿名档。当时没有任何一处能回答「这一跳到底
        # 带没带 cookie」，只能靠一层层猜。
        #
        # 只记形状，不记值：cookie 的**个数**、有没有出口、带没带 bearer。
        cookies = headers.get("Cookie") or headers.get("cookie") or ""
        log.info("page for account=%s cookies=%d egress=%s bearer=%s headers=%d",
                 found.account_id, len([c for c in cookies.split(";") if c.strip()]),
                 "yes" if gate.settings.proxy else "no",
                 "yes" if authorization else "no", len(headers))
        # 发出去的那些头的**名字**（不含值）：诊断「同一份凭据，手工取是登录态、
        # 经这一跳就不是」这类问题时，唯一能把两边对齐的东西。
        log.info("page headers out: %s", sorted(k.lower() for k in headers))
        log.info("page headers in:  %s", sorted(k.lower() for k in request.headers))

    if found is not None and not pool.ledger(found.account_id).current(found.seat, found.binding_id):
        return _no_pass(rest, request, settings)

    # **一次生成占一个名额，直到那一条流结束。** 取在这里、还挂在流上（见下面的
    # `_releasing`）：如果还在这里，第二发还在生成时第三发就被放行了，闸就没了。
    slot = ""
    send_timeout: int | None = None
    if (not is_sandbox and rest == SEND_PATH and request.method == "POST"
            and seat not in (None, seats.OWNER)
            and not (settings.managed_sessions or settings.public_benefit)):
        slot = f"{found.account_id}/{seat}"
        send_timeout = _send_timeout(body)
        permit = sends.take(slot)
        if permit is None:
            log.warning("seat %s already has %d generations in flight",
                        seat, sends.in_flight(slot))
            return _too_many_generations(seat, sends.limit)
        slot = permit
    if rest in upload_flow.CREATE and request.method == 'POST' and upload_flow.remaining(gate):
        return _upload_cooldown(upload_flow.remaining(gate))
    public_job = None
    task_kind = (public_tasks.kind(rest, request.method, body)
                 if (settings.managed_sessions or settings.public_benefit) else None)
    if task_kind and found is not None:
        if pool._sync is None:
            return JSONResponse({'error': 'public_authority_unavailable'}, status_code=503)
        import secrets
        task_id = secrets.token_urlsafe(24)
        task_client = public_tasks.TaskClient(pool._sync)
        task_client.continuation = task_kind == 'upload' and capabilities.is_upload_processing(rest)
        try:
            if task_kind == 'upload':
                lease_id = await upload_admission.start_upload(
                    task_client, found, task_id, disconnected=request.is_disconnected)
            else:
                lease_id = await task_client.start(found, task_id, task_kind)
        except upload_admission.Disconnected:
            return Response(status_code=499)
        except public_tasks.Draining:
            return JSONResponse({'detail': '服务正在更新，请稍后发起新任务。'}, status_code=503, headers={'Retry-After': '30'})
        except public_tasks.Busy:
            obs.decision('capacity', 'upload_admission_timeout' if task_kind == 'upload'
                         else 'account_task_busy', 429)
            return JSONResponse({'detail': '账号正在处理其他任务，请稍后再试。'}, status_code=429)
        except public_tasks.Denied as exc:
            return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
        public_job = (task_client, lease_id, task_id, task_kind)
        from . import task_execution
        execution = task_execution.register(pool, task_id, task_kind, request_resources.get())
        if task_kind == 'chat':
            from . import task_status
            task_status.start(pool, task_id, found)
        if task_kind == 'upload' and capabilities.is_upload_processing(rest):
            # These references already passed policy ownership checks. Persist
            # before dispatch so restart can poll only this visitor's files.
            files = policy.resources_in(rest, request.query_params, body)
            if files:
                task_client.observe_upload(lease_id, task_id, files)
    async def _open():
        # `learn=account_target`: a Set-Cookie from an alternate host must not
        # land in the account's jar.
        return await gate.open(method=request.method, url=url,
                               headers=headers, body=body,
                               learn=account_target)

    if source_key is not None:
        attempts = _list_attempts.setdefault(pool, {}).setdefault(found.account_id, deque())
        waited = False
        while True:
            if await request.is_disconnected():
                return Response(status_code=499)
            if current_identity() != found:
                return _no_pass(rest, request, settings)
            shared_wait = history_cooldown.remaining(gate)
            if shared_wait:
                return JSONResponse({'detail': 'History temporarily rate limited', 'code': 'history_rate_limited'},
                    status_code=429, headers={'retry-after': str(shared_wait), 'cache-control': 'no-store',
                                              'x-chatshare-history-cooldown': '1'})
            now = time.monotonic()
            while attempts and now - attempts[0] >= LIST_WINDOW_SECONDS:
                attempts.popleft()
            cooldown = _cache.get(cooldown_key)
            retry_delay = (max(0, int(dict(cooldown[2])["retry-after"]) - (now - cooldown[0]))
                           if cooldown else 0)
            budget_delay = (max(0, LIST_WINDOW_SECONDS - (now - attempts[0]))
                            if len(attempts) >= LIST_WINDOW_REQUESTS else 0)
            delay = max(retry_delay, budget_delay)
            lastgood = _cache.get(source_key) or _cache.get(key)
            valid_lastgood = lastgood and now - lastgood[0] < LIST_STALE_SECONDS
            if waited and pool._sync is not None and (delay <= 0 or valid_lastgood):
                try:
                    if not await authority_valid(found):
                        return _no_pass(rest, request, settings)
                except RuntimeError:
                    return JSONResponse({"error": "authorization_unavailable"}, status_code=503)
                waited = False
                continue  # Recheck binding, expiry and budget after that await.
            if delay <= 0:
                # No await between reservation and opening: other queries in
                # this event loop cannot reserve the same remaining slot.
                attempts.append(now)
                break
            if valid_lastgood:
                return _history_from_source(lastgood, book, seat, pool, found)
            # Cold queries wait for real data, never fabricate an empty list.
            # Short checkpoints make revocation/disconnect responsive even if
            # Retry-After is long; cancellation leaves no reserved slot.
            waited = True
            await asyncio.sleep(min(delay, .25))

    if cooldown_key is not None:
        from . import history_budget
        release_history = await history_budget.get(gate).acquire()
        request_resources.get().releases.append(release_history)
        # Authorization/ownership can change while a different reader runs.
        if current_identity() != found:
            return _no_pass(rest, request, settings)
        if conversation_id and not book.owns(conversation_id, seat):
            return _not_yours(rest, seat)
    shared_wait = history_cooldown.remaining(gate) if cooldown_key is not None else 0
    if shared_wait:
        return JSONResponse({'detail': 'History temporarily rate limited', 'code': 'history_rate_limited'},
            status_code=429, headers={'retry-after': str(shared_wait), 'cache-control': 'no-store',
                                      'x-chatshare-history-cooldown': '1'})
    if cooldown_key is not None:
        obs.emit('upstream', 'upstream.request', path=obs.route_template(rest),
                 method='GET', detail='history reader foreground; budget shared_inflight')
    try:
        if send_timeout is None:
            upstream = await _open()
        else:
            upstream = await _open_with_deadline(_open(), send_timeout)
            if upstream is None:
                # 上游在这一发的整个读超时里没给第一个字节。**明确报错，不留空白
                # 回复**：回一个 504，客户端显示它自己的错误界面，而不是让乘客
                # 对着一个永远不填的气泡等到 300 秒的套接字超时。
                log.warning("send gave up after %ss for seat %s", send_timeout, seat)
                pool.outcome(worker.account_id, seat, False, 0,
                             f"no first byte in {send_timeout}s")
                sends.release(slot)
                return JSONResponse(
                    {"detail": "等待上游响应超时，生成结果未知。请先刷新对话查看状态，避免重复发送。"},
                    status_code=504)
    except upload_flow.Cooling as cooling:
        if public_job is not None:
            task_client, lease_id, task_id, _ = public_job
            task_client.finish(lease_id, task_id, 'failed')
        return _upload_cooldown(cooling.seconds)
    except PoolAcquireTimeout:
        if public_job is not None:
            task_client, lease_id, task_id, _ = public_job
            task_client.finish(lease_id, task_id, 'failed')
        return _upload_busy()
    except BaseException as error:
        proxy_failed = (request.method == 'POST' and upload_flow.api('/' + rest)
                        and isinstance(error, RequestsError) and error.code == CurlECode.PROXY)
        if public_job is not None and (rest in upload_flow.CREATE or proxy_failed):
            # Preparation creates metadata, not a long-running parsing job.
            # No request is replayed; release our failed local preparation.
            task_client, lease_id, task_id, _ = public_job
            task_client.finish(lease_id, task_id, 'failed')
        # 拿到名额但没走到流那一步：**当场上交**，不然这个席位会一直少一个名额。
        if slot:
            sends.release(slot)
        if proxy_failed:
            return _upload_proxy_failed()
        raise
    obs.upstream_status(upstream.status)
    if work_send and upstream.status < 400:
        # A send upstream accepted is one Work message spent. Counted after the
        # status, not before: a refused request must not consume the seat's
        # allowance, and the estimate is what the cap is checked against next.
        allowances.work_record(usage_scope)
    if public_job is not None and upstream.status >= 400:
        # Error decoding and rejection rendering return early below. A known
        # upstream rejection is terminal even when that error body is invalid.
        task_client, lease_id, task_id, _ = public_job
        task_client.finish(lease_id, task_id, 'failed')
        public_job = None
    if rest in upload_flow.CREATE and upstream.status == 429:
        delay = upload_flow.observe(gate, upstream.header('retry-after'))
        await upstream.close()
        return _upload_cooldown(delay)
    if found is not None and not pool.ledger(found.account_id).current(found.seat, found.binding_id):
        await upstream.close()
        if slot:
            sends.release(slot)
        return _no_pass(rest, request, settings)
    if cooldown_key is not None and upstream.status == 429:
        history_cooldown.observe(gate, upstream.header('retry-after'))
        # Never run an error envelope through the success-only list filter.
        # No upstream error body is reflected: it may contain account data.
        await upstream.close()
        retry_headers = {"content-type": "application/json", "cache-control": "no-store",
                         "retry-after": str(_list_retry_seconds(upstream.header("retry-after")))}
        if cooldown_key[0] == 'conversation-cooldown':
            retry_headers['x-chatshare-history-cooldown'] = '1'
        retry_body = b'{"detail":"History temporarily rate limited","code":"history_rate_limited"}'
        _cache[cooldown_key] = (time.monotonic(), 429, list(retry_headers.items()), retry_body)
        _prune_cache()
        if source_hit and time.monotonic() - source_hit[0] < LIST_STALE_SECONDS:
            return _history_from_source(source_hit, book, seat, pool, found)
        if hit is None or time.monotonic() - hit[0] >= stale_seconds:
            return Response(retry_body, status_code=429, headers=retry_headers)
    if hit is not None and upstream.status == 429 and time.monotonic() - hit[0] < (LIST_STALE_SECONDS if key[0] == "list" else 60):
        # The one thing this cache exists to prevent: a passenger shown a wall
        # because upstream is throttling the account we are all sharing. The
        # copy is the same account's own list, at most a minute old.
        await upstream.close()
        log.warning("upstream 429 on %s; serving the copy from %.0fs ago",
                    rest, time.monotonic() - hit[0])
        _cache.move_to_end(key)
        return await _buffered_response(request, hit[3], hit[1], dict(hit[2]))
    if upstream.status >= 400 and kind == "chat":
        # Upstream answered this way — not a refusal of ours. Logged because a
        # passenger's "Content failed to load / Try Again" is either our wall or
        # this, and the denial log only covers the first. A benign 404 from
        # upstream is normal here (the frontend asks for paths it knows may not
        # exist), so only the alarming ones are warnings.
        level = log.warning if upstream.status >= 500 or upstream.status == 429 else log.info
        level("upstream status=%s path=%s method=%s", upstream.status, rest, request.method)
        if rest == SEND_PATH and upstream.status >= 400:
            # **上游拒了一条发送**，而乘客看到的是「点了没反应」。这时候要回答的是
            # 「它拒的是什么形状」：把这一次请求体的**顶层键名**记下来（不记值）。
            # 实测 2026-10-16：带附件的那一发回 400，纯文字那一发 200，而两边的差别
            # 只能从键名上看出来。
            # 只记**请求**那一侧：响应是流，在这里读会把它吃掉（而 send 正是流）。
            # 钥匙孔再往里一层：附件藏在 `messages` 里（实测 2026-10-16：顶层没有
            # 附件字段），所以把每一段消息的**键名**与内容条目的形状也记下来。
            level("  the send we asked with: %s", _body_keys(body))
            level("  its messages: %s", _message_shape(body))
    report_send = None
    if (not is_sandbox and rest == SEND_PATH and kind == "chat"
            and upstream.status >= 400):
        # Log only fixed classification labels. Error HTML can contain challenge
        # tokens or reflected request data, and often starts with >4 KB of CSS.
        try:
            raw_error = await _read_bounded(upstream)
            if screener is not None:
                raw_error = screener.scrub(raw_error.decode("utf-8", "strict")).encode()
        except (ValueError, UnicodeDecodeError):
            if slot:
                sends.release(slot)
            return _unsafe_response()
        log.warning("send rejected by upstream: status=%s marks=%s bytes=%d "
                    "scan_truncated=%s", upstream.status,
                    rejections.markers(raw_error), len(raw_error),
                    len(raw_error) > rejections.SCAN_BYTES)
        error_headers = _response_headers(upstream, origin, settings.runner_site, screener)
        error_response = await _buffered_response(
            request, raw_error, upstream.status, error_headers)
        _attach_set_cookies(error_response, upstream, screener)
        if slot:
            sends.release(slot)
        if worker is not None and seat not in (None, seats.OWNER):
            pool.outcome(worker.account_id, seat, False,
                         int((time.monotonic() - started) * 1000),
                         f"upstream {upstream.status}")
        return error_response

    if not is_sandbox and rest == SEND_PATH and seat not in (None, seats.OWNER):
        # A send. Report what became of it — **the status only, never the body**:
        # the business site's log is for "which step failed", not for what was
        # said. The owner seat is skipped because it is not a purchased seat and
        # nobody will ever ask about it.
        #
        # **成功不能只看响应头。** 200 可能是 HTML、流里可能是 error、流可能
        # 半途断掉。成功要等流正常结束且出现终止标记；失败在这里立刻记。
        if upstream.status >= 400:
            pool.outcome(worker.account_id, seat, False,
                         int((time.monotonic() - started) * 1000),
                         f"upstream {upstream.status}")
        else:
            report_send = {
                "account_id": worker.account_id, "seat": seat,
                "started": started, "status": upstream.status,
            }
    content_type = upstream.header("content-type")
    plan = capabilities.response_plan(rest, request.method, upstream.status, content_type,
        public=is_static or capability_public, sandbox=is_sandbox, capability=configured_capability)
    if library_download and 300 <= upstream.status < 400 and upstream.status != 304:
        locations = [v for k, v in upstream.pairs if k.lower() == 'location']
        target = rewrite.rewrite_text(locations[0], origin) if len(locations) == 1 else ''
        resource = generated_files.file_resource(target, origin)
        await upstream.close()
        if (not resource or resource.startswith('generated-library:')
                or not book.knows(library_download, seat)):
            obs.decision('file', 'file_redirect_unrecognized', 502)
            return JSONResponse({'error': 'file_redirect_unrecognized'}, status_code=502,
                                headers={'cache-control': 'no-store'})
        book.claim(resource, seat)
        if not book.knows(resource, seat):
            return _not_yours(rest, seat)
        return Response(status_code=upstream.status, headers={'location': target,
                        'cache-control': 'private, no-store', 'referrer-policy': 'no-referrer'})
    if library_download and request.method == 'GET' and upstream.status in (200, 206):
        mime = content_type.split(';', 1)[0].strip().lower()
        if mime == 'application/json' or mime.endswith('+json') or mime == 'text/html':
            await upstream.close()
            obs.decision('file', 'file_response_unrecognized', 502)
            return JSONResponse({'error': 'file_response_unrecognized'}, status_code=502,
                                headers={'cache-control': 'no-store'})
        plan = capabilities.Codec.BYTES
    if rest == SEND_PATH + '/resume' and plan is capabilities.Codec.SSE:
        obs.emit('send', 'stream.resume_result', ok=upstream.status < 400,
                 status=upstream.status, detail='stream_response', persist=False)
    if plan is capabilities.Codec.NONE:
        await upstream.close()
        if slot:
            sends.release(slot)
        return Response(b"", status_code=upstream.status, headers=_response_headers(upstream, origin, settings.runner_site, None))
    # Only the document is a chat page. The widget is a different application
    # under our origin, so the courtesy layer and the surface cookie both stop at
    # the boundary: marking a stranger's interface, or choosing which surface it
    # boots into, would be editing a page that is not ours.
    is_document = plan is capabilities.Codec.HTML and not is_sandbox
    browser_hints = None
    out_headers = _response_headers(upstream, origin, settings.runner_site, screener)
    if plan is capabilities.Codec.BYTES and generated_files.EXECUTOR_FILE.fullmatch(rest):
        disposition = upstream.header('content-disposition')
        # Keep the upstream filename for native downloads and force attachment handling.
        if not disposition.lower().startswith('attachment'):
            out_headers = {key: value for key, value in out_headers.items()
                           if key.lower() != 'content-disposition'}
            out_headers['content-disposition'] = 'attachment'
        out_headers['cache-control'] = 'private, no-store'
        out_headers['content-security-policy'] = "sandbox; default-src 'none'"
        out_headers['x-content-type-options'] = 'nosniff'
    if library_download:
        out_headers['cache-control'] = 'private, no-store'
        out_headers['content-security-policy'] = "sandbox; default-src 'none'"
        out_headers['x-content-type-options'] = 'nosniff'
    if is_document:
        # The document carries the courtesy layer — the stylesheet inline, and the
        # script URL that busts the script's own cache — so a stale document is
        # stale *enforcement*, not a stale page.
        #
        # Measured, and it is why a deploy looked like it had not happened: the
        # response had no `cache-control` at all, so Chrome cached the HTML
        # heuristically. A browser kept `guard.js?v=b563af5292` while the server
        # was serving `v=36507cb98c`, and none of the new rules were in the
        # document that browser was running. Clearing the cache fixed it, which
        # is not something a passenger should have to do — and nothing would have
        # told them to.
        #
        # `no-cache` rather than `no-store`: the document may be kept, it just has
        # to be revalidated every time, so upstream's own validators still save
        # the transfer when nothing has changed.
        out_headers["cache-control"] = "no-cache, must-revalidate"
    if is_static:
        # Content-hashed names, identical bytes for every seat: cache them until
        # the hash changes, which is what a hash is for. This is the header that
        # lets Cloudflare hold them instead of asking us for 4.4 MB every time.
        out_headers["cache-control"] = "public, max-age=31536000, immutable"
    if rule is not None:
        # A seat-scoped answer must never be reusable out of a cache.
        #
        # The URL is identical for every seat — the identity travels in a cookie,
        # not in the path — so a stored copy is a copy that can be handed to the
        # wrong passenger. Measured: after entering a seat, the sidebar painted
        # the owner's conversations from the browser's own cache of an earlier
        # request to the same URL, and it stayed painted. The app's `localStorage`
        # had already been cleared and was empty; this was the HTTP cache, and
        # only `no-store` closes it.
        out_headers["cache-control"] = "no-store"

    if plan in (capabilities.Codec.SSE, capabilities.Codec.BYTES):
        # Pass-through: streams must never be buffered, and bodies we cannot
        # rewrite gain nothing from being held in memory. A stream is framed by
        # its own delimiters, so any declared length on it would be a lie.
        # **透传的 body 一律不带长度。** 我们已经在响应头里丢掉了
        # `content-encoding`（curl 会自动解压），压缩前的 Content-Length 与
        # 实际字节数不一致；HTTP/2 下这会被判成协议错误。流本来就没有可信
        # 长度，二进制也一样——交给 chunked/HTTP2 framing。
        out_headers.pop("content-length", None)
        if rewrite.is_stream(content_type):
            out_headers["x-accel-buffering"] = "no"
        body_stream = upstream.stream()
        if found is not None:
            body_stream = _bound_stream(body_stream, pool.ledger(found.account_id), found)
        raw_research = (rest == SEND_PATH and seat is not None
                        and upstream.status < 400 and plan is capabilities.Codec.SSE)
        if (rest == SEND_PATH + '/resume' and request.method == 'POST'
                and seat is not None and upstream.status < 400
                and plan is capabilities.Codec.SSE):
            # Reconnect can deliver the final generated image after the original
            # send disconnected. The conversation was authorized on ingress;
            # observe its completed tool output before normal stream screening.
            body_stream = generated_files.observe_images_stream(body_stream, book, seat)
        if plan is capabilities.Codec.SSE and screener is not None and not raw_research:
            body_stream = _screen_stream(body_stream, screener,
                allow_json_lines=(capabilities.is_upload_processing(rest)
                                  and request.method == 'POST'))
        if rule is not None and rule.mode == "claim":
            # The only moment the new id exists is inside this stream.
            body_stream = _claiming(
                body_stream,
                isolate.ClaimScanner(rule.key, seat, book),
                # Only the send creates conversations, so only the send can make
                # the conversation list stale; a claimed file changes other lists
                # that are not cached.
                ((lambda: _forget_lists(worker.account_id, seat, preserve_lastgood=True))
                 if rest == SEND_PATH else None),
            )
        if raw_research:
            # Trusted evidence must precede lossy browser projection. The bound
            # source and claim scanner above still gate creation/ownership;
            # every byte leaving this observer must pass mandatory screening.
            body_stream = generated_files.observe_images_stream(body_stream, book, seat)
            body_stream = research.observe_stream(body_stream, book, seat)
            if screener is not None:
                body_stream = _screen_stream(body_stream, screener)
        if rest == SEND_PATH and seat not in (None, seats.OWNER):
            # Same stream, second question: what did this turn actually use.
            body_stream = _counting(body_stream, usage_scope, worker.quota)
        if slot:
            # 流什么时候结束，名额什么时候还。上游关掉、客户端断开、我们抛异常，
            # 三种都要还——所以挂在 `finally` 上。
            body_stream = _releasing(body_stream, slot)
        if report_send is not None:
            info = report_send
            body_stream = _send_stream(
                body_stream,
                lambda ok, detail: pool.outcome(
                    info["account_id"], info["seat"], ok,
                    int((time.monotonic() - info["started"]) * 1000), detail),
                info["status"],
                idle_budget=(lambda: task_execution.TTL[execution.kind]) if public_job is not None else None)
        response = StreamingResponse(
            body_stream, status_code=upstream.status, headers=out_headers
        )
    else:
        try:
            raw = await _read_bounded(upstream)
            if (not is_sandbox and found is not None and upstream.status == 404
                    and rest.endswith('/interpreter/download')):
                repaired = await generated_files.recover_context(
                    worker, book, seat, rest, request.method, request.url.query,
                    upstream.status, raw, _read_bounded)
                if repaired is not None:
                    upstream, raw = repaired
                    if current_identity() != found:
                        return _no_pass(rest, request, settings)
                    out_headers = _response_headers(upstream, origin, settings.runner_site, screener)
                    out_headers['cache-control'] = 'no-store'
                obs.upstream_status(upstream.status)
            if plan in (capabilities.Codec.HTML, capabilities.Codec.JSON,
                        capabilities.Codec.TEXT):
                text = raw.decode("utf-8", "strict")
                if plan is capabilities.Codec.JSON:
                    if raw:
                        parsed = json.loads(text)
                        if (found is not None and request.method == 'GET' and upstream.status == 200
                                and not is_sandbox and rest == 'backend-api/wham/usage'):
                            obs.observe_work_quota(parsed)
                    out_headers["content-type"] = "application/json"
                if screener is not None:
                    raw = screener.scrub(text).encode()
            elif screener is not None and screener.needs_work_bytes_binary(raw):
                # 二进制不解码，但凭据不能借「我是图片」绕过去：命中字段名或
                # 已知令牌就拒（2026-10-18，评审里「伪装成二进制的敏感 JSON
                # 不能绕过」那条）。
                if slot:
                    sends.release(slot)
                return _unsafe_response()
        except (ValueError, UnicodeDecodeError) as error:
            if slot:
                sends.release(slot)
            from .observability import emit
            emit("response", "response.decode_failed", ok=False, status=upstream.status,
                 error="decode", path=rest, method=request.method,
                 detail=(f"response plan decode: {type(error).__name__}; codec={plan.value}; "
                         f"stream_mime={rewrite.is_stream(content_type)}"))
            if (rule is not None and rule.mode == "items" and upstream.status == 200
                    and not is_sandbox):
                # A scoped Work list that does not decode is exactly the body
                # this rule must never pass through. The product answer is an
                # empty list, not a decode error on a page that is otherwise
                # fine — and the log names the route and seat, never the body.
                log.warning("scoped list unreadable on %s for seat %s; returning empty",
                            rest, seat)
                return Response(
                    b'{"items":[]}', status_code=200,
                    headers={"content-type": "application/json",
                             "cache-control": "no-store",
                             "content-length": "11"},
                )
            return _unsafe_response()
        if slot:
            # 发送正常走的是上面那条流分支；走到这里说明上游没按流回。
            # **不能漏**：漏掉的话这个席位从此永久少一个名额。
            sends.release(slot)
        if report_send is not None:
            info = report_send
            completed = False  # A buffered non-SSE response is never a completed send.
            pool.outcome(info["account_id"], info["seat"], completed,
                         int((time.monotonic() - info["started"]) * 1000),
                         "buffered response completed" if completed
                         else "buffered response without completion")
        if is_document:
            # 上游给我们的那一份**是什么**：长度 + 有没有未登录的标记。
            # 这一行是为了把「镜像取到的」和「乘客浏览器收到的」对齐——
            # 两边都量过之后才知道问题出在取的那一步还是发的那一步。
            log.info("document from upstream: %d bytes, signed_out=%s",
                     len(raw), b"logged-out" in raw[:200000])
            if ((settings.managed_sessions or settings.public_benefit)
                    and kind == 'chat' and upstream.status == 200):
                browser_hints = await asyncio.to_thread(browser_session.context, raw)
        # The catalogue is filtered here rather than in the pass-through branch:
        # this is the one response whose *contents* decide what the frontend
        # offers, so it has to be rewritten even when it names no official host.
        models_path = not is_sandbox and chosen.is_models_path(rest)
        # Both steps below are CPU-bound and, for the biggest bodies on this page
        # (a 13.8 MB widget descriptor, 5 MB chunks), that CPU is measured in
        # seconds. Running it on the event loop serialises every other request
        # behind it; running it in a thread keeps the loop free to make progress
        # on everything else.
        if plan in (capabilities.Codec.HTML, capabilities.Codec.JSON,
                    capabilities.Codec.TEXT) and (
            models_path or is_document or rewrite.needs_rewrite(raw)
            or (screener is not None and not is_sandbox
                and screener.needs_work_bytes(raw))
        ):
            raw = await asyncio.to_thread(
                _rewrite_body, raw, origin, is_sandbox, prefix_assets,
                None if is_sandbox else screener,
                chosen.tools if models_path else None,
                guard.tags(chosen.closed, chosen.scopes,
                           await allowances.notes(usage_scope),
                           chosen.removed, chosen.shown,
                           chosen.switches) if is_document else "",
                settings.runner_site,
                # 只有自带客户端档案的号才注入垫片；sandbox/runner 是第三方
                # 内容，垫片会把它们弄坏，也不该按聊天页的身份运行。
                identity.tags(gate.settings.client)
                if is_document and not is_sandbox else "",
                tab_binding.tags(passes, found,
                                 settings.control_door if settings.public_benefit
                                 else settings.authorization_entry,
                                 native_history=settings.managed_sessions and not settings.public_benefit)
                if is_document and not is_sandbox and found is not None
                and (settings.managed_sessions or settings.public_benefit) else "",
            )
        if not is_sandbox and rest == "backend-api/share/post" and upstream.status == 200:
            raw = rewrite.public_share_permalink(raw, origin)
        if plan in (capabilities.Codec.HTML, capabilities.Codec.JSON, capabilities.Codec.TEXT) and not is_sandbox and not chosen.account_wide and (is_document or isolate.is_loader(content_type)):
            # Upstream sometimes renders the sidebar, or a whole conversation,
            # into the page itself. The API filters never see that copy.
            try:
                filtered = await asyncio.to_thread(isolate.filter_loader, raw, book,
                                                   seat, is_document)
            except ValueError as error:
                log.warning("server-rendered data refused for seat %s on %s: %s",
                            seat, rest, error)
                if is_document:
                    # A person on a link to somebody else's conversation. The API
                    # answer is a 403 the app turns into a new chat; a document
                    # gets the same outcome directly.
                    return RedirectResponse("/", status_code=302,
                                            headers={"cache-control": "no-store"})
                return _not_yours(rest, seat)
            if filtered is not raw:
                # Now one seat's view of a URL every seat shares, like any
                # scoped answer.
                raw = filtered
                out_headers["cache-control"] = "no-store"
        generated_files.observe_descriptor(
            rest, request.method, upstream.status, raw, origin, book, seat,
            library=commercial_library)
        if (settings.public_benefit and found is not None and upstream.status == 200
                and generated_files._ROUTE.fullmatch(rest)):
            # Give the descriptor's download URL a signed expectation. Native
            # downloads and iframes cannot send the tab-binding header.
            try:
                descriptor = json.loads(raw)
                target = descriptor.get('download_url') if isinstance(descriptor, dict) else None
                resource = generated_files.file_resource(target, origin) if isinstance(target, str) else None
                if descriptor.get('status') == 'success' and resource and book.knows(resource, seat):
                    descriptor['download_url'] = generated_files.bind_url(target, origin, passes, found)
                    raw = json.dumps(descriptor, ensure_ascii=False).encode()
                    out_headers['cache-control'] = 'private, no-store'
                    out_headers['referrer-policy'] = 'no-referrer'
            except (ValueError, AttributeError, TypeError):
                pass  # Descriptor validation above is authoritative; never grant from malformed data.
        if rule is not None and rule.mode == "claim":
            # Not every creation is a stream. A file's id comes back in an
            # ordinary JSON body, and the scan is the same either way.
            isolate.ClaimScanner(rule.key, seat, book).feed(raw)
        if (rule is not None and rule.claim_keys and request.method == 'POST'
                and upstream.status == 200):
            # A creation response is ordinary JSON — a project's id is nested
            # (`resource.gizmo.gizmo.id`), an automation's is flat. The client
            # never asks for these ids again with any ownership proof, so the
            # moment they exist is the only moment they can be claimed.
            isolate.claim_json(raw, rule.claim_keys, seat, book, rest)
        if request.method == "POST" and rest.startswith("backend-api/files"):
            # **Only creations.** A `file_id` in a GET response (`files/<id>/simple`,
            # the library's list) is upstream echoing an id back, not this seat
            # giving birth to it. Scanning those would let a seat claim every
            # library item it can list — the exact leak the per-item filter
            # exists to prevent — and it was latent while the library answered
            # 403. The upload handshake and its reservation are POSTs.
            for resource_key in ("file_id", "reservation_id", "upload_reservation_id"):
                isolate.ClaimScanner(resource_key, seat, book).feed(raw)
        if rest == "backend-api/files":
            # 握手：把握手里的 `upload_url` 搬到自己域上，浏览器接下来的 PUT
            # 才走得通（那条 URL 指向上游的 blob 主机，跨源、CORS 不放我们）。
            raw = _move_upload_url(raw, origin, book, seat)
        if seat is not None and upstream.status == 200:
            try:
                if ((settings.managed_sessions or settings.public_benefit)
                        and not chosen.account_wide and rest.rstrip('/') == 'backend-api/pins'):
                    raw = isolate.filter_pins(raw, book, seat)
                    out_headers['cache-control'] = 'no-store'
                elif not chosen.account_wide and rest == research.REPORTS:
                    raw = research.filter_reports(raw, book, seat)
                elif re.fullmatch(r"backend-api/conversations?/[A-Za-z0-9_-]+", rest):
                    research.observe_history(book, seat, json.loads(raw))
                    generated_files.observe_images_history(book, seat, json.loads(raw))
                    generated_files.observe_files_history(book, seat, json.loads(raw))
                    generated_files.remember_contexts(gate, book, seat, json.loads(raw))
                    if ((settings.managed_sessions or settings.public_benefit)
                            and found is not None and request.method == 'GET'):
                        await public_tasks.reconcile_observed_history(pool, found, json.loads(raw))
            except (ValueError, UnicodeError):
                return _unsafe_response()
        if rule is not None and rule.mode == "list":
            # After the rewrite, so the URLs inside the items are already ours.
            # Deliberately not on the loop's thread pool: these bodies are tens
            # of kilobytes, and a thread hop costs more than the parse.
            # The sidebar is the one response that carries titles, and the only
            # moment they exist — the send stream knows the id and nothing else.
            source_raw = raw
            raw = isolate.filter_list(
                raw, rule.key, book, seat,
                on_seen=((lambda seen: pool.push_titles(worker.account_id, found.scope, seen))
                         if rest == "backend-api/conversations" else None))
            if scoped_sidebar and rest == 'backend-api/conversations' and request.method == 'GET' and upstream.status == 200:
                rows = json.loads(raw)['items']
                normal = request.query_params.get('exclude_conversation_origin') == 'tpp'
                book.remember_sidebar([(row['id'], {**({'conversation_origin': 'chat'} if normal else {}),
                                                    **sidebar.meta(row)}) for row in rows])
            if source_key is not None and upstream.status == 200:
                # Only validated, screened JSON enters this server-only cache.
                # Unfiltered rows never bypass filter_list on a cache hit.
                _cache[source_key] = (time.monotonic(), 200, list(out_headers.items()), source_raw)
        elif rule is not None and rule.mode == "items":
            # Work's account-level collections: projects, automations and the
            # file library. Filtered per item, and **fails closed** — a body
            # that is not the measured envelope becomes an empty list rather
            # than being passed through. A non-200 is an error from upstream,
            # which carries no account collection; it is not a list to empty.
            if upstream.status == 200:
                raw = isolate.filter_items(raw, rule.item_keys, book, seat, rest)
        elif chosen.account_wide and source_key is not None and upstream.status == 200:
            _cache[source_key] = (time.monotonic(), 200, list(out_headers.items()), raw)
        elif (rest == quota.LIMITS_PATH and seat not in (None, seats.OWNER)
                and not (settings.managed_sessions or settings.public_benefit)):
            # The interface and the wall read the same number, or a seat is
            # offered something the next request would refuse.
            raw = isolate.apply_share(raw, quota.LIMITS_FIELD,
                                      await allowances.board(usage_scope))
        elif rule is not None and rule.mode == "trim":
            raw = isolate.trim_fields(raw, rule.keep, seat)
        elif rule is not None and rule.mode == "owner":
            if request.method == 'POST' and rule.claim_keys:
                # The creation response is how a project is born; emptying it
                # would refuse the passenger the very id they just created. The
                # claim above already recorded it. Reads of the same path still
                # take the account-level rule below.
                pass
            else:
                try:
                    raw = isolate.empty_for_others(raw, seat, rule.key, rest)
                except ValueError as error:
                    # A body we cannot empty is a body we might hand over whole. The
                    # **reason** goes in the log: the last time this fired, all it
                    # said was "refused", and finding out why meant reproducing the
                    # call from scratch. The message carries the fields it did see,
                    # never their contents.
                    log.warning("account-level not emptyable on %s for seat %s: %s",
                                rest, seat, error)
                    return _not_yours(rest, seat)
        elif rule is not None and rule.mode == "keep":
            # Measured to carry none of the account's collections (the body is a
            # set of capability flags) — so it passes through untouched. The
            # entry's job is to shadow the coarse group rule below it, which
            # would otherwise try to empty a list that is not there and refuse.
            pass
        out_headers["content-length"] = str(len(raw))
        if rest == SEND_PATH + '/resume':
            # Fixed classifications only; never log the peer's free text or cursor.
            code = ''
            try:
                error = json.loads(raw).get('error', {})
                candidate = error.get('code', '') if isinstance(error, dict) else ''
                if candidate in ('not_found', 'conversation_not_found', 'stream_not_found',
                                 'invalid_request', 'rate_limit_exceeded', 'token_expired'):
                    code = candidate
            except (ValueError, AttributeError, TypeError):
                pass
            obs.emit('send', 'stream.resume_result', ok=upstream.status < 400,
                     status=upstream.status, detail='code ' + (code or 'unclassified'), persist=False)
        # 缓存存的是**明文**快照：缓存键里没有 Accept-Encoding，命中时再按
        # 当前请求的能力压缩，否则先前存下的 gzip 会被发给只接受明文的客户端。
        cacheable = key is not None and upstream.status == 200 and (
            key[0] != 'conversation'
            or (not _account_generating(pool, found.account_id, conversation_id)
                and _finished_conversation(raw)))
        if cacheable:
            out_headers['cache-control'] = 'no-store'
        response = await _buffered_response(request, raw, upstream.status, out_headers)
        # Only a good answer is worth keeping — a cached error is a second
        # failure served later.
        if found is not None and not pool.ledger(found.account_id).current(found.seat, found.binding_id):
            return _no_pass(rest, request, settings)
        # This is the actual upstream response, not a cache hit, synthetic
        # refusal or navigation shell. Keep ownership and explicit archive state.
        if sidebar_detail and account_target:
            cid = sidebar_detail[1]
            if upstream.status == 404:
                book.remember_sidebar([(cid, {'detail_missing': True})])
                response.headers['x-chatshare-sidebar-detail'] = 'missing'
            elif upstream.status == 200:
                item = json.loads(raw)
                if isinstance(item, dict) and item.get('conversation_id', item.get('id', cid)) == cid:
                    meta = sidebar.meta(item)
                    if isinstance(item.get('mapping'), dict) or isinstance(item.get('messages'), list):
                        meta['detail_missing'] = False
                        response.headers['x-chatshare-sidebar-detail'] = 'available'
                    book.remember_sidebar([(cid, meta)])
        if scoped_sidebar and request.method in ('DELETE', 'PATCH') and upstream.status in (200, 204):
            try:
                payload = json.loads(body) if request.method == 'PATCH' and body else None
            except ValueError:
                payload = None
            change = sidebar.mutation(rest, request.method, payload)
            if change is not None:
                book.remember_sidebar([change])
        if cacheable:
            _cache[key] = (
                time.monotonic(), upstream.status, list(out_headers.items()), raw
            )

    if public_job is not None:
        task_client, lease_id, task_id, task_kind = public_job
        if isinstance(response, StreamingResponse):
            source = response.body_iterator
            if task_kind == 'chat':
                response.headers['x-chatshare-task-id'] = task_id
            def observe_research(parent, tool):
                task_status.update(pool, task_id, conversation=parent)
                execution.kind = 'research'
                detached.task._chatshare_conversation_id = parent
                if mutation is not None:
                    mutation[1] = parent
                task_client.observe(lease_id, task_id, parent, tool)
            def observe_chat(parent, message):
                task_status.update(pool, task_id, conversation=parent)
                detached.task._chatshare_conversation_id = parent
                if mutation is not None:
                    mutation[1] = parent
                task_client.observe_chat(lease_id, task_id, parent, message)
            tracked = public_tasks.track(source, kind=task_kind, status=upstream.status,
                finish=lambda state: task_client.finish(lease_id, task_id, state),
                observe=observe_research,
                observe_chat=observe_chat, progress=execution.progress,
                on_end=(lambda state: task_status.update(pool, task_id, state=state)) if task_kind == 'chat' else None)
            release_resources = request_resources.get().retain()
            async def producer_finished():
                try:
                    obs.emit('send', 'stream.producer_end', ok=detached.error is None,
                             status=upstream.status,
                             detail=(f'task {task_id}; consumer_disconnected {int(detached.disconnected.is_set())}; '
                                     f'received_bytes {detached.received_bytes}; yielded_bytes {detached.yielded_bytes}; '
                                     f'exception {type(detached.error).__name__ if detached.error else "none"}'),
                             persist=False)
                finally:
                    await release_resources()
            detached = public_tasks.DetachedStream(tracked, on_finished=producer_finished, interrupted=lambda:task_client.interrupted(lease_id,task_id,worker,worker.ledger))
            execution.task = detached.task
            detached.task._chatshare_account_id = found.account_id
            detached.task._chatshare_conversation_id = mutation_target
            pool._public_streams.add(detached.task)
            detached.task.add_done_callback(pool._public_streams.discard)
            response.body_iterator = detached.__aiter__()
        elif upstream.status >= 400:
            task_client.finish(lease_id, task_id, 'failed')
        elif task_kind == 'upload':
            task_client.finish(lease_id, task_id, 'completed')
    _prune_cache()
    # Public bundles carry no account identity. Synthetic expiry cookies prevent
    # Nginx from caching them; retain filtering here and cleanup on entry/API/HTML.
    _attach_set_cookies(response, upstream, screener, clear_existing=not is_static)
    if browser_hints is not None:
        # After upstream Set-Cookie, before any browser script runs. A previous
        # workspace hint otherwise makes the official session watcher sign out
        # this valid document and redirect to AUTH without an upstream 401.
        browser_session.attach(response, browser_hints)
    # The surface is **not** forced here any more. The app writes
    # `oai-chat-surface-mode` itself when the passenger toggles, reads it while
    # booting and clears it afterwards; the measured default is 聊天 (Work boots
    # only for the value `work`). A forced `chat` on every document meant the
    # choice never survived a reload. Both surfaces are reachable through the
    # switcher — see `policy.ModeSwitch` and `guard.py`.
    return response


# 上游的实时通道挂在一个**会变的编号前缀**下：实测见过 `p2/`、`p5/`、`p13/`，
# 前缀是部署/分片的一部分，不是协议的一部分。把它写死成某一个的后果是
# 页面每 2–3 秒吃一个 403，发送随后显示 "Failed to fetch"——而 HTTP 那一发
# 上游其实回了 200（2026-10-18 实测）。
WS_PATH = re.compile(r"^p[0-9]{1,4}/ws/")


def _ws_topics(text: str, book, seat: str, topics: set[str],
               pending: set[int], subscribes: set[int]) -> None:
    """Remember what this connection itself asked for.

    Measured shapes both turn up: `{id, command:{type:"subscribe", topic_id}}`
    and `{type:"subscribe", topic}`. The command id is kept too: the answers to
    it carry no conversation and are the one unattributable shape that must
    pass. Anything else is ignored.

    **Subscribing is not a grant.** The pubsub is the account's, not the
    seat's, so any seat can name any conversation as a topic on the wire. If
    the name alone entered `topics`, the commercial seat could subscribe to a
    public session's channel and receive its events (`test_n5`, 2026-11-20).
    A topic is this seat's only when the ledger says so — the same `owns` check
    the `conversation_id` path applies to a frame. The command's id is still
    recorded separately: the upstream echoes the client's own command back
    verbatim, and that echo leaks nothing, but it is not evidence the topic is
    ours, so it authorizes no later event (see `_ws_item_ok`).
    """
    try:
        doc = json.loads(text)
    except ValueError:
        return
    for item in (doc if isinstance(doc, list) else [doc]):
        if not isinstance(item, dict):
            continue
        command_id = item.get("id")
        own_id = isinstance(command_id, int) and not isinstance(command_id, bool)
        if own_id:
            pending.add(command_id)
        command = item.get("command")
        if not isinstance(command, dict):
            command = item
        topic = command.get("topic_id") or command.get("topic")
        if not isinstance(topic, str) or not topic:
            continue
        if command.get("type") == "subscribe":
            if own_id:
                subscribes.add(command_id)
            if book.owns(topic, seat):
                topics.add(topic)
        elif command.get("type") == "unsubscribe":
            topics.discard(topic)


def _ws_shape(payload: bytes, flags) -> str:
    """Keys of a dropped frame, for the denial log. Values are never logged."""
    if not flags & WsFlag.TEXT:
        return "binary"
    try:
        doc = json.loads(payload)
    except ValueError:
        return "unparsable"
    if isinstance(doc, list):
        inner = sorted(doc[0]) if doc and isinstance(doc[0], dict) else type(doc[0]).__name__ if doc else "empty"
        return f"list({len(doc)}) item_keys={inner}"
    if not isinstance(doc, dict):
        return type(doc).__name__
    keys = sorted(doc)
    body = doc.get("payload")
    nested = sorted(body) if isinstance(body, dict) else ""
    return f"{keys} payload_has={nested}"


def _ws_item_ok(doc: dict, book, seat: str, topics: set[str],
                pending: set[int], subscribes: set[int]) -> bool:
    """Whether one event in a frame belongs to `seat` — see `_ws_keep`."""
    ids = [doc.get("conversation_id")]
    body = doc.get("payload")
    if isinstance(body, dict):
        ids.append(body.get("conversation_id"))
    named = [i for i in ids if isinstance(i, str) and i]
    if named:
        return all(book.owns(i, seat) for i in named)
    command_id = doc.get("id")
    own_id = isinstance(command_id, int) and not isinstance(command_id, bool)
    # The answer to a command this connection sent (`{id, reply}`): its id is
    # the client's own, so nothing in it belongs to another seat.
    if own_id and "reply" in doc and command_id in pending:
        return True
    # The upstream's echo of this connection's own `subscribe` (`{id, command}`):
    # forwarded by id alone because it is the client's own bytes, not because
    # its topic is trusted. `_ws_topics` deliberately did not record an unowned
    # topic, so this echo authorizes no later event on it.
    if own_id and command_id in subscribes:
        command = doc.get("command")
        if isinstance(command, dict) and command.get("type") == "subscribe":
            return True
    topic = doc.get("topic_id") or doc.get("topic")
    if not isinstance(topic, str):
        command = doc.get("command")
        topic = command.get("topic_id") or command.get("topic") if isinstance(command, dict) else None
    # Re-checked at frame time, not just at subscribe time: ownership can be
    # released between the two, and a topic is this seat's only while the
    # ledger says the conversation is.
    return isinstance(topic, str) and topic in topics and book.owns(topic, seat)


def _ws_keep(payload: bytes, flags, book, seat: str, topics: set[str],
             pending: set[int] | None = None,
             subscribes: set[int] | None = None) -> bytes | None:
    """The part of one downstream frame `seat` may receive, or None.

    The channel is the account's own pubsub. An event belongs to `seat` when it
    names a conversation this seat owns; an event with no conversation to
    attribute passes only as the answer to a subscription this very connection
    asked for — and the topic in that subscription is itself an owned
    conversation, never merely a name the client sent (`_ws_topics`). Frames
    arrive as one object or as a batch array — measured 2026-10-18, and the
    batch spelling is what the client actually receives. Everything else —
    binary, unparsable, another seat's conversation, a topic nobody here
    subscribed to — is dropped.
    """
    if not flags & WsFlag.TEXT:
        return None
    try:
        doc = json.loads(payload)
    except ValueError:
        return None
    pending = pending or set()
    subscribes = subscribes or set()
    if isinstance(doc, dict):
        return payload if _ws_item_ok(doc, book, seat, topics, pending, subscribes) else None
    if isinstance(doc, list):
        kept = [item for item in doc
                if isinstance(item, dict)
                and _ws_item_ok(item, book, seat, topics, pending, subscribes)]
        return json.dumps(kept).encode() if kept else None
    return None


def _sandbox_label_origin(origin: str, settings) -> bool:
    """Whether an `Origin` names a sandbox alias of our own public host.

    The deep research widget's document is served at `<label>.<our host>`. Its
    `subscribe` response names a realtime socket at the apex, and the browser
    stamps the **document's** origin on that handshake — measured 2026-09-18,
    handshake attempts from `connector-*.<our host>` beside the apex one. The
    socket is ours, so the label cannot be the thing that decides: refusing it
    leaves the widget's own subscription without a channel.

    Classification is `route_of`'s, not a pattern of our own: an alias of the
    apex is a sandbox, the runner subdomain is the runner, a foreign domain is
    neither. Every authorization check in `_relay_websocket` still runs after
    this — this widens *where* a socket may come from, not *who* may open one.
    """
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        return False
    apex = urlsplit(settings.public_origin or "").netloc.lower()
    host = parsed.netloc.lower()
    if not apex or not host.endswith("." + apex):
        return False
    return route_of(SimpleNamespace(headers={"host": host}), settings, "")[0] == "sandbox"


@request_lifetime
async def _relay_websocket(websocket: WebSocket, path: str, pool: Pool,
                           passes: bytes) -> None:
    """Forward `p<n>/ws/...` to upstream through the account's own Gate.

    Only the realtime path family is allowed (`p` + shard digits + `/ws/`): the
    app polls or retries it, and without it the UI keeps eating 403s (measured:
    every 2–3 seconds). The
    handshake is authenticated by the same seat pass as everything else; the
    upstream connection uses the account's cookies, UA and egress, so it is the
    same client as the proxied HTTP traffic.
    """
    kind, _, _ = route_of(websocket, pool.template, path)
    obs.routing(websocket, kind, path)
    expected_origin = pool.template.public_origin
    origin = websocket.headers.get('origin') or ""
    # The apex, or one of its sandbox labels: the widget document lives on a
    # label and connects from there, while the socket itself is addressed at the
    # apex (see `_sandbox_label_origin`). Everything below — pass, `__cs_binding`,
    # account authorization and per-seat filtering — is unchanged.
    if (kind != 'chat' or not expected_origin
            or not (origin == expected_origin
                    or _sandbox_label_origin(origin, pool.template))):
        obs.decision('origin', 'websocket_origin_denied', 403)
        await websocket.close(code=4403)
        return
    if not WS_PATH.match(path):
        obs.decision('policy', 'websocket_route_denied', 404)
        await websocket.close(code=4404)
        return
    candidate = seats.read_pass(passes, websocket.cookies.get(seats.COOKIE))
    if (candidate is not None
            and (pool.template.managed_sessions or pool.template.public_benefit)
            and websocket.query_params.get('__cs_binding') != tab_binding.binding(passes, candidate)):
        obs.decision('seat', 'document_binding_changed', 409)
        await websocket.close(code=4409)
        return
    if candidate is not None:
        try:
            await pool._hydrate(candidate.account_id)
            if pool._sync is not None and not await pool._sync.authorize(candidate):
                candidate = None
        except RuntimeError:
            candidate = None
    found = seats.read_pass(passes, websocket.cookies.get(seats.COOKIE), pool.ledger) if candidate else None
    if found is None:
        obs.decision('seat', 'pass_or_binding_invalid', 403)
        await websocket.close(code=4403)
        return
    # **乘客席位：开通道，但下游帧按会话归属过滤。** 这条通道是账号级
    # pubsub（V3-GOAL 记录：`p<n>/ws/user/<用户>` + `subscribe {topic_id}`），
    # 而账号的事件里是我们开的所有席位共用的会话。研究组件挂在它上面——实测
    # 2026-10-18：点开组件的唯一动作就是连这条通道，被拒之后组件显示
    # 「无法打开 应用」。所以不能一律拒绝；过滤放在下游：只转发
    #   (a) 帧里点名的 `conversation_id` 属于本席位（ledger 归属），或
    #   (b) 对本连接自己刚订阅的 topic 的应答（没有会话可归属的那几帧）。
    # 其余一律丢弃——默认拒绝与这份文件其余部分同一方向。
    passenger = None if found.seat == seats.OWNER else found.seat
    worker = await pool.worker(found.account_id)
    if worker is None:
        obs.decision('seat', 'account_unavailable', 404)
        await websocket.close(code=4404)
        return
    if worker.policy.account_wide:
        passenger = None
    book = None if passenger is None else worker.ledger.scoped(found.seat, found.binding_id)
    gate = worker.gate
    settings = gate.settings
    # 实时通道的上游是 ws.chatgpt.com，不是 HTTP 的 chatgpt.com（实测：
    # 把 /pN/ws/... 发给 chatgpt.com 得到的是 200 的 SPA 页面，不是握手）。
    upstream = urlsplit(settings.ws_origin or settings.upstream_origin)
    secure = upstream.scheme in ("https", "wss")
    scheme = "wss" if secure else "ws"
    from urllib.parse import parse_qsl, urlencode
    query = urlencode([(name, value) for name, value in parse_qsl(websocket.url.query, keep_blank_values=True)
                       if name != '__cs_binding'])
    uri = f"{scheme}://{upstream.netloc}/{path}" + (f"?{query}" if query else "")
    client = settings.client
    headers = {
        "Cookie": gate.cookies(),
        "User-Agent": ((client.user_agent if client else "")
                       or settings.user_agent),
        "Originator": settings.originator or "chatgpt.com",
        "Accept-Language": (client.locale if client else "") or settings.locale,
        "Origin": settings.upstream_origin,
    }
    if client is not None:
        if client.language:
            headers["oai-language"] = client.language
        if client.device_id:
            headers["oai-device-id"] = client.device_id
    protocols = [str(p) for p in (websocket.scope.get("subprotocols") or []) if p]
    if protocols:
        headers["Sec-WebSocket-Protocol"] = ", ".join(protocols)

    try:
        async with gate.ws_connect(uri, headers) as remote:
            await websocket.accept()
            log.debug("ws: seat %s opened %s", found.seat, path[:40])
            access_deadline = seats.deadline(passes, websocket.cookies.get(seats.COOKIE)) or time.time()
            topics: set[str] = set()
            pending: set[int] = set()
            # Ids of this connection's own `subscribe` commands. Kept apart from
            # `pending` so their echo is forwarded without also forwarding the
            # echo of `connect`, whose command shape says nothing about what
            # belongs to this seat.
            subscribes: set[int] = set()
            dropped = 0
            # Which side ended this socket is not visible downstream: the relay
            # closes the browser with 1000 either way. Keep the upstream's own
            # code and the last activity gap so a reconnect can be attributed
            # (measured 2026-11-04: an idle path drops the upstream socket at
            # ~62s while the browser sees a clean close).
            opened_at = time.monotonic()
            last_upstream_at = opened_at
            last_client_at = opened_at
            client_code = None

            async def client_to_remote() -> None:
                nonlocal dropped, last_client_at, client_code
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        client_code = message.get("code")
                        return
                    last_client_at = time.monotonic()
                    if time.time() >= access_deadline:
                        return
                    text = message.get("text")
                    if text is not None:
                        if passenger is not None:
                            _ws_topics(text, book, passenger, topics, pending, subscribes)
                        await remote.send_str(text)
                    elif message.get("bytes") is not None:
                        # Upstream frames are the ones that need attribution; an
                        # outbound frame is this seat's own browser asking for
                        # its own things. Forward it, and note its size because
                        # the text log cannot show it.
                        await remote.send_bytes(message["bytes"])

            async def remote_to_client() -> None:
                nonlocal dropped, last_upstream_at
                while True:
                    payload, flags = await remote.recv()
                    last_upstream_at = time.monotonic()
                    if time.time() >= access_deadline:
                        return
                    if worker.screener and worker.screener.needs_work_bytes(payload):
                        payload = worker.screener.scrub(payload.decode("utf-8", "strict")).encode()
                    if passenger is not None:
                        kept = _ws_keep(payload, flags, book, passenger, topics,
                                        pending, subscribes)
                        if kept is None:
                            dropped += 1
                            if dropped <= 5:
                                log.info("ws: seat %s dropped frame keys=%s",
                                         passenger, _ws_shape(payload, flags))
                            elif dropped in (10, 100, 1000):
                                log.info("ws: seat %s dropped %d frames not attributable to it",
                                         passenger, dropped)
                            continue
                        payload = kept
                    if flags & WsFlag.TEXT:
                        await websocket.send_text(payload.decode("utf-8"))
                    else:
                        await websocket.send_bytes(payload)

            tasks = [asyncio.create_task(client_to_remote()),
                     asyncio.create_task(remote_to_client())]
            ended_by = "deadline"
            error_type = ""
            done = []
            try:
                done, _pending = await asyncio.wait(tasks, timeout=max(0, access_deadline-time.time()), return_when=asyncio.FIRST_COMPLETED)
                if done:
                    ended_by = "upstream" if tasks[1] in done else "client"
                if done and time.time() >= access_deadline:
                    ended_by = "deadline"
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            upstream_code = None
            try:
                code = getattr(remote, "close_code", None)
                upstream_code = int(code) if code is not None else None
            except (TypeError, ValueError):
                upstream_code = None
            downstream_code = None
            with contextlib.suppress(Exception):
                await websocket.close(code=1000)
                downstream_code = 1000
            for task in done:
                error = None if task.cancelled() else task.exception()
                if error and not isinstance(error, (WebSocketDisconnect,
                                                    WebSocketClosed,
                                                    asyncio.CancelledError)):
                    error_type = type(error).__name__
                    if ended_by == "upstream":
                        ended_by = "error"
                    log.warning("ws relay ended: %s", error_type)
            now = time.monotonic()
            log.info("ws: seat %s relay ended (ended_by=%s upstream=%s dropped=%s)",
                     found.seat, ended_by, upstream_code, dropped)
            obs.ws_ended(
                ended_by=ended_by,
                upstream_code=upstream_code,
                downstream_code=downstream_code,
                client_code=client_code,
                duration_ms=int((now - opened_at) * 1000),
                idle_ms=int((now - last_upstream_at) * 1000),
                client_idle_ms=int((now - last_client_at) * 1000),
                dropped=dropped,
                error=error_type,
            )
    except WebSocketDisconnect:
        pass
    except Exception as error:                     # noqa: BLE001
        obs.decision('upstream', 'websocket_upstream_failed', 502)
        log.warning("ws upstream failed for %s: %s",
                    found.account_id, type(error).__name__)
        with contextlib.suppress(Exception):
            await websocket.close(code=1011)


def body_workers() -> int:
    """How many threads may run the CPU-bound body work at once.

    The default executor sizes itself from `os.cpu_count()`, which inside a
    container is the *host's* CPU count even when the container is capped much
    lower. Up to 16 threads then each get their own glibc malloc arena, and each
    arena keeps the high-water mark of the multi-MB page bodies it once held.
    Four threads already exceed the two CPUs the production container has.
    Ported from public mirror-mvp app.py:3076-3095.
    """
    raw = os.environ.get("MIRROR_BODY_WORKERS", "")
    try:
        value = int(raw) if raw.strip() else 4
    except ValueError:
        value = 4
    return max(1, min(value, 16))


def create_app(pool: Pool) -> FastAPI:
    capabilities.parse(pool.template.capabilities)
    @contextlib.asynccontextmanager
    async def lifespan(app):
        # Bounded before anything can call `asyncio.to_thread`.
        executor = ThreadPoolExecutor(max_workers=body_workers(),
                                      thread_name_prefix="mirror-body")
        asyncio.get_running_loop().set_default_executor(executor)
        await pool.start()
        try:
            yield
        finally:
            try:
                await pool.aclose()
            finally:
                # The loop keeps a reference to the executor; release its
                # threads so repeated in-process app starts (tests, reloads) do
                # not accumulate.
                executor.shutdown(wait=False, cancel_futures=True)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.exception_handler(AccountSourceUnavailable)
    async def authority_unavailable(request, exc):
        from . import errorpage
        if errorpage.navigating(request):
            return HTMLResponse(errorpage.page(503, home=pool.template.authorization_entry or "/"),
                                status_code=503, headers={"cache-control": "no-store"})
        return JSONResponse({"error": "authorization_unavailable",
                             "request_id": errorpage.current_request_id()}, status_code=503)

    # What seat passes are signed with. Same secret as the carpool call, derived
    # apart — see `seats.pass_key`. Process-level rather than per account: a pass
    # names its account inside the signature, so one key covers all of them, and
    # a per-account key would mean a rotated key signed out one car at a time.
    from .observability import install as install_observability
    install_observability(app, pool)
    passes = seats.pass_key(pool.template.control_key)
    from . import support_download
    support_download.install(app, pool, passes, _forward)

    # 体检用的接口。**注册在 Catch-all 之前**：不然 `/internal/probe` 会被当成
    # 一条上游路径转发出去，而那个地址在 OpenAI 那里是一个 404——看起来像
    # 「探活端点不存在」，实际上是我们自己把它送走了。
    #
    # 没配密钥时整条路由不存在（和业务站的 `/internal/*` 一个规矩）：忘了配
    # 的后果是「体检调不通」，不是「谁都能探任何一个号」。
    if pool.template.control_key:

        @app.post("/internal/probe")
        async def probe_account(request: Request) -> Response:
            given = request.headers.get("x-mirror-internal-key", "")
            if not hmac.compare_digest(given, pool.template.control_key):
                # 不记录收到的值：它可能是一次试探，而日志会被人看到。
                log.warning("probe refused: wrong key")
                return JSONResponse({"error": "denied"}, status_code=403)
            body = await request.json()
            account_id = str(body.get("account_id") or "")[:64]
            # P0.3：探针也走 owner。控制面把这个号当前 owner 的实例 id 带上；
            # 如果它说的不是本进程，就拒绝——非 owner 不该探这个号，也不该
            # 让自己的探测结果被记成这个号的健康事实。
            #
            # 没带 instance_id 的是兼容期的旧控制面，保持原行为；日志里标出来，
            # 这样"护栏覆盖了哪些调用方"是可查的。
            given_instance = str(body.get("instance_id") or "")[:64]
            if given_instance and given_instance != pool.instance_id:
                log.warning("probe refused: caller is not the runtime owner")
                return JSONResponse({"account_id": account_id,
                                     "error": "not_owner"}, status_code=409)
            if not given_instance:
                log.info("probe without instance_id (legacy caller) account=%s",
                         account_id)
            # 用**这个号自己的**那套东西（同 jar / 同出口 / 同 UA）。
            try:
                async with asyncio.timeout(PROBE_BOOTSTRAP_SECONDS):
                    worker = await pool.worker(account_id)
            except TimeoutError:
                result = {'account_id': account_id, 'probe_stage': 'bootstrap',
                          'probe_timeout': True, 'error': 'probe_timeout',
                          'identity_verified': False}
            else:
                if worker is None:
                    # 不在池子里、或者已经被业务站下线。调用方把它记成 absent，
                    # 而不是「探活失败」。
                    return JSONResponse({"account_id": account_id, "state": "absent"})
                result = await worker.gate.probe()
            # 回答里带上自己是谁，调用方可以据此核对结果属于哪个实例。
            result['instance_id'] = pool.instance_id
            obs.emit('health', 'health.probe', account_id=account_id,
                ok=bool(result.get('identity_verified')),
                status=int(result.get('api') or 0),
                error='timeout' if result.get('probe_timeout') else '' if result.get('identity_verified') else 'unknown',
                detail=('page {}; api {}; identity {}; tier {}; plan_http {}; error {}; phase {}'.format(
                    result.get('page', 0), result.get('api', 0),
                    result.get('identity_state', 'unverified'), result.get('tier_state', 'unverified'),
                    result.get('plan_status', 0), result.get('plan_error', ''), result.get('probe_stage', 'unknown'))))
            return JSONResponse(result)

    @app.get("/__chatshare/health")
    async def chatshare_health() -> Response:
        return JSONResponse({"status": "ok"})

    @app.websocket("/{path:path}")
    async def websocket_route(websocket: WebSocket, path: str = "") -> None:
        # Same seat pass as the HTTP side; only the realtime path family.
        await _relay_websocket(websocket, path, pool, passes)

    @app.api_route("/", methods=METHODS)
    @app.api_route("/{path:path}", methods=METHODS)
    async def forward(request: Request, path: str = "") -> Response:
        response = await _forward(request, path, pool, passes)
        projection = getattr(request.state, 'sidebar_projection', None)
        if projection and response.status_code in (200, 429, 500, 502, 503, 504):
            from . import sidebar
            found, book, spec = projection
            if seats.read_pass(passes, _pass_of(request), pool.ledger) != found:
                return _no_pass(path, request, pool.template)
            rows = book.sidebar_rows()
            if rows is None:
                return _no_pass(path, request, pool.template)
            if rows or response.status_code == 200:
                page = sidebar.page(rows, spec)
                missing = sum(not sidebar.title_of(row) for _, row in rows)
                obs.emit('history', 'history.sidebar_projection', status=200, method='GET',
                         path='/backend-api/conversations',
                         detail=(f'offset {spec[0]} limit {spec[1]} chat_only {int(spec[2])} '
                                 f'owned {len(rows)} visible {page["total"]} returned {len(page["items"])} '
                                 f'without_title {missing} source_status {response.status_code}'))
                output = JSONResponse(page, headers={'cache-control':'no-store'})
                for name, value in response.raw_headers:
                    if name == b'set-cookie':
                        output.raw_headers.append((name, value))
                return output
        if pool.template.public_benefit and response.status_code < 400:
            renewed = seats.renew_public_pass(passes, _pass_of(request),
                getattr(request.state, 'public_authorized', None))
            if renewed:
                value, age = renewed
                response.set_cookie(seats.COOKIE, value, path='/', samesite='lax',
                                    httponly=True, secure=True, max_age=age)
                response.headers['cache-control'] = 'no-store'
        return response

    return app
