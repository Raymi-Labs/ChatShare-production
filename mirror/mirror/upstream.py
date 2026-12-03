"""The one place that opens a connection to the upstream.

Every outbound request goes through here. That is not a style preference: egress,
TLS fingerprint and credentials have to agree on *every* request. The moment a
second place builds a request, one of the two drifts, and the symptom is an
account that "sometimes" looks logged out — the most expensive kind of bug to
chase, because it looks like the upstream being flaky.
"""
from __future__ import annotations

from .observability import observe_open, strip_internal, probe_metadata

import asyncio
import base64
import json
import logging
import re
import time
from typing import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from functools import wraps
from contextvars import ContextVar
from io import BytesIO
from curl_cffi.const import CurlOpt
from .lifetime import current
from urllib.parse import urlsplit

from curl_cffi.requests import AsyncSession

from . import identity
from . import transport_timing
from .config import Settings
from .cookies import Jar, name_of
from .rewrite import HOP_BY_HOP, REQUEST_DROP

log = logging.getLogger("mirror.gate")

# Refresh this long before the token actually expires, so a request cannot be
# caught mid-flight with a token that dies between here and upstream.
TOKEN_MARGIN_SECONDS = 120
TOKEN_FALLBACK_TTL = 600
# After a failed refresh, wait this long before trying again.
REFRESH_RETRY_SECONDS = 60

# The browser half of the conversation is a long-lived stream, so the socket has
# to survive long idle gaps between tokens.
#
# **注意：它不负责「上游不出字」那件事，实测过**（2026-10-16）：给一条流式请求
# 传一个更小的 `timeout=`，头一到它就不再管了——一个「先回头、然后三个字节都不发」
# 的服务端，`timeout=1` 照样跑满三秒。所以那个上限不能靠这里，它由 `app.py` 里
# 一段**不等它**的看门逻辑来做（`_open_with_deadline`）。这个 300 秒留着，是因为
# 它管的是另一件事：一条真的卡死的连接最终要有人收掉。
TIMEOUT_SECONDS = 300
# The control collector waits 40s, including cold worker lookup (10s). Health
# must return a partial diagnosis before that client disconnects, not keep a
# 300s chat-transport request running after its only observer has left.
PROBE_TIMEOUT_SECONDS = 25


def _signed_in(body: str) -> bool:
    """页面里有没有**账号自己的东西**。

    判据是量出来的，不是想出来的（`carpool/fleet_health.py` 的模块文档里
    记了三种错过的写法）。这里**故意重复**那段正则：两个服务分开部署，
    各有各的进程和依赖；共享一个包意味着镜像要多背一份业务站的代码。

    一份匿名的降级页也能打开发送，所以「页面能开」和「这个号能用」是两件事。
    """
    return bool(re.search(r'"email":"[^"]+"', body)
                or re.search(r'"planType":"[a-z_]+"', body)
                or re.search(r'"id":"user-[^"]+"', body))


def _header_pairs(response) -> list[tuple[str, str]]:
    """Response headers as (name, value) pairs, duplicates preserved.

    `Set-Cookie` must not be collapsed: upstream routinely sends several in one
    response and a dict would silently keep only the last.
    """
    headers = response.headers
    pairs: list[tuple[str, str]] = []

    get_list = getattr(headers, "get_list", None)
    set_cookies = []
    if callable(get_list):
        try:
            set_cookies = [str(v) for v in get_list("set-cookie")]
        except Exception:
            set_cookies = []

    multi = getattr(headers, "multi_items", None)
    source = multi() if callable(multi) else headers.items()
    for name, value in source:
        name = str(name)
        if name.lower() == "set-cookie":
            continue
        pairs.append((name, str(value)))

    if not set_cookies:
        single = headers.get("set-cookie")
        set_cookies = [str(single)] if single else []
    pairs.extend(("set-cookie", value) for value in set_cookies)
    return pairs


def _usable(token: str, now: float) -> bool:
    """Is this token worth stamping on a request?

    **An expired token is worse than none.** Measured on a Pro account imported
    from the old pool: `/api/auth/session` answers with a token whose `exp` is a
    week in the past, and a request carrying it comes back `401 token_revoked` —
    while the same request with the cookie alone is 200. Stamping it therefore
    breaks every page, including the parts that never needed a bearer.

    A token we cannot read an `exp` from is treated as usable: that is the
    existing fallback (`TOKEN_FALLBACK_TTL`), and refusing it would sign out
    accounts whose tokens are merely unparseable.
    """
    if not token:
        return False
    exp = _exp_of(token)
    if not exp:
        return True
    return now < exp - TOKEN_MARGIN_SECONDS


def _exp_of(token: str) -> float:
    """`exp` of a JWT, or a conservative guess when it is not one."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload)).get("exp") or 0)
    except Exception:
        return 0.0


_operations = ContextVar("gate_operations", default=())


def leased(method):
    @wraps(method)
    async def call(self, *args, **kwargs):
        self._hold(nested=True)
        lease = [self, True]
        token = _operations.set((*_operations.get(), lease))
        try:
            return await method(self, *args, **kwargs)
        finally:
            lease[1] = False
            _operations.reset(token)
            self._release()
    return call


def _learn_session(jar: Jar, cookies: list[str], origin: str, data: object) -> None:
    # A 200 session document can still report failed refresh alongside a token.
    # Keep genuine deletions, but never replace a usable session with the
    # positive cookie issued by that explicitly failed exchange. Other cookie
    # families (Cloudflare, UI) retain their normal lifecycle.
    if not isinstance(data, dict) or data.get("error"):
        incoming = Jar({}, origin)
        incoming.learn(cookies, origin)
        rejected = {name for name in incoming.snapshot()
                    if "session-token" in name.lower()}
        cookies = [raw for raw in cookies if name_of(raw) not in rejected]
        log.warning("session refresh reported error; positive session updates refused")
    jar.learn(cookies, origin)


class Upstream:
    """A live upstream response. Consumed exactly once, then closed."""

    def __init__(self, response, jar: Jar | None, release=None, origin="https://chatgpt.com/") -> None:
        self._release = release
        self._response = response
        self._is_closed = False
        owner = current.get()
        if owner is not None:
            owner.responses.append(self)
        self.status: int = response.status_code
        self.pairs: list[tuple[str, str]] = _header_pairs(response)
        # Whatever upstream set becomes part of the bundle we present next time,
        # which is how a refreshed cf_clearance gets adopted without a re-harvest.
        # Not for a host that is not the account's: its `__cf_bm` would replace
        # the account's own under the same name.
        self._session_jar = jar if urlsplit(origin).path.rstrip("/") == "/api/auth/session" else None
        self._origin = origin
        if jar is not None and self._session_jar is None:
            jar.learn([value for name, value in self.pairs if name.lower() == "set-cookie"], origin)

    def header(self, name: str) -> str:
        lowered = name.lower()
        for key, value in self.pairs:
            if key.lower() == lowered:
                return value
        return ""

    def _learn_session_body(self, body: bytes) -> None:
        if self._session_jar is None:
            return
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            data = {"error": "invalid_session_document"}
        _learn_session(self._session_jar,
            [value for name, value in self.pairs if name.lower() == "set-cookie"],
            self._origin, data)
        self._session_jar = None

    async def stream(self) -> AsyncIterator[bytes]:
        # app._read_bounded consumes stream(), including for session JSON.
        # Only that small endpoint needs a deferred cookie decision. Refuse
        # rotation if the body is incomplete or oversized; never buffer SSE.
        session_body = bytearray() if self._session_jar is not None else None
        try:
            async for chunk in self._response.aiter_content():
                if chunk:
                    if session_body is not None:
                        if len(session_body) + len(chunk) <= 1024 * 1024:
                            session_body.extend(chunk)
                        else:
                            session_body = None
                    yield chunk
            if session_body is not None:
                self._learn_session_body(bytes(session_body))
        finally:
            await self.close()

    async def read(self) -> bytes:
        try:
            body = await self._response.acontent()
            if len(body) <= 1024 * 1024:
                self._learn_session_body(body)
            return body
        finally:
            await self.close()

    async def close(self) -> None:
        if self._is_closed:
            return
        self._is_closed = True
        release, self._release = self._release, None
        try:
            await self._response.aclose()
        except Exception:
            pass
        finally:
            if release is not None:
                release()


class Gate:
    """Holds the credential bundle, the egress and the connection pool."""

    # Jitter range (seconds). Chosen so the inter-request gap looks like a
    # human pausing briefly between turns, while keeping total added latency
    # well below the threshold of human perception for a conversational UI.
    _SERIAL_JITTER_MIN = 0.06
    _SERIAL_JITTER_MAX = 0.18

    @property
    def _history_cooldown_until(self):
        from .history_budget import get
        return get(self).cooldown_until

    @_history_cooldown_until.setter
    def _history_cooldown_until(self, value):
        from .history_budget import get
        get(self).cooldown_until = value

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.jar = Jar(settings.cookies, settings.upstream_origin, settings.cookie_expires)
        # The harvested token is used only while it is still good for something.
        # See `_usable`: a stale one stamped on a request is an outright refusal.
        self._token = settings.access_token if _usable(settings.access_token, time.time()) else ""
        # A token we cannot read an `exp` off is still usable; treat it as good
        # for the fallback window rather than refreshing it on every request.
        self._expires_at = (
            _exp_of(self._token) or (time.time() + TOKEN_FALLBACK_TTL)
        ) if self._token else 0.0
        self._next_try = 0.0
        self._token_lock = asyncio.Lock()
        # 这个号在这个进程里第几次出网。日志里的顺序是诊断这类问题的唯一线索。
        self._seq = 0
        self._leases = 0
        self._drained = asyncio.Event()
        self._drained.set()
        self._retirement = None
        self._closed = False
        self._accepting = True
        self._session = self._new_session()
        self._telemetry_session = None
        self._upload_session = None
        self._websocket_session = None
        self._static_session = None
        self._runner_session = None
        self._sandbox_session = None
        # Per-account request serialisation. Every outbound chat/API request
        # acquires this lock before hitting the network, so upstream always
        # sees at most one in-flight request per account at a time.  Telemetry,
        # file-upload and WebSocket paths use dedicated sessions and are
        # intentionally excluded: they are either low-signal noise or already
        # long-lived streams that cannot be interleaved with a queue.
        #
        # Why: five users sharing one account produce concurrent requests that
        # arrive at the upstream within milliseconds of each other.  That burst
        # pattern has no analogue in a single-user browser session and is a
        # detectable signal even when every other dimension (UA, device id,
        # locale, TLS fingerprint) is already locked to the account profile.
        # Serialising eliminates the concurrent-request signal entirely; the
        # added latency per request is a random 60–180 ms jitter which is well
        # below the threshold of human perception for a conversational UI.
        self._serial_lock = asyncio.Lock()

    def _new_session(self, max_clients: int = 10, *, direct: bool = False) -> AsyncSession:
        settings = self.settings
        return transport_timing.TimedAsyncSession(
            # The account's own fingerprint when the operator set one. A value
            # curl_cffi does not know raises here, at the moment the account is
            # first used, rather than silently falling back to a fingerprint
            # somebody chose not to use.
            impersonate=settings.fingerprint or "chrome",
            proxy=None if direct else settings.proxy,
            timeout=TIMEOUT_SECONDS,
            # Redirects are the caller's business: a 302 has to reach the browser
            # with its Location rewritten, not be followed here.
            allow_redirects=False, discard_cookies=True,
            max_clients=max_clients,
            curl_infos=list(transport_timing.CURL_INFOS),
        )

    def _transport(self, url: str, method: str = "GET") -> AsyncSession:
        # Real socket regression: ten stalled analytics headers exhaust the
        # default curl pool, preventing even a ready research widget from being
        # requested. Keep only the two observed analytics routes in a separate,
        # bounded pool. Do not drop telemetry, change credentials/fingerprint or
        # expand the core pool. Jar learning and request leases still belong to
        # this same Gate, including retirement while analytics is in flight.
        target = urlsplit(url)
        from . import upload_flow
        if method in ("POST", "PUT") and ((target.netloc == self.upstream_host and upload_flow.api(target.path))
                or upload_flow.blob(url)):
            if self._upload_session is None:
                self._upload_session = self._new_session(max_clients=4)
                self._upload_session.acquire_timeout = 10
            return self._upload_session
        if (target.netloc == self.upstream_host
                and target.path in ('/ces/v1/rgstr', '/ces/v1/telemetry/intake')):
            if self._telemetry_session is None:
                self._telemetry_session = self._new_session(max_clients=2)
            return self._telemetry_session
        # Static assets are content-hashed public files that carry no account
        # credentials and are identical for every seat. The SOCKS5 proxy rejects
        # their burst on page load with curl:97, but the host reaches upstream
        # directly at 200. Measured: same URL, direct → 200, proxied → curl:97.
        # A separate direct session keeps the proxy only on credentialed traffic.
        from . import policy
        if (target.netloc == self.upstream_host
                and target.path.lstrip("/").startswith(policy.PUBLIC_ASSETS)):
            if self._static_session is None:
                self._static_session = self._new_session(max_clients=20, direct=True)
            return self._static_session
        # The reply widget runner (cdn.platform.openai.com / dil.*) is an
        # external CDN that carries no account credentials. The SOCKS5 proxy
        # rejects it with curl:97; it must be fetched direct.
        from .config import RUNNER_HOST
        if target.netloc == RUNNER_HOST or target.netloc.endswith("." + RUNNER_HOST):
            if self._runner_session is None:
                self._runner_session = self._new_session(max_clients=4, direct=True)
            return self._runner_session
        # The deep research sandbox (web-sandbox.oaiusercontent.com) is a
        # public CDN that carries no account credentials. The SOCKS5 proxy
        # rejects requests to it with curl:97. Fetch it direct, same pattern
        # as static assets and runner.
        from .config import SANDBOX_HOST
        if (target.netloc == SANDBOX_HOST
                or target.netloc.endswith("." + SANDBOX_HOST)):
            if self._sandbox_session is None:
                self._sandbox_session = self._new_session(max_clients=8, direct=True)
            return self._sandbox_session
        return self._session

    def token_now(self) -> str:
        """当前在用的 access token（含刷新后的）。只在同步判断里读一个字符串。"""
        return self._token

    @property
    def upstream_host(self) -> str:
        return self.settings.upstream_origin.split("://", 1)[1]

    @staticmethod
    async def _ws_keepalive(remote, interval: float) -> None:
        """Ping the upstream realtime socket while it is idle.

        Measured 2026-11-04: an unpinged upstream socket is reclaimed by the
        path at ~62s, which makes the browser reconnect and re-read a whole
        conversation. One protocol-level ping every 20s kept the connection
        past the 146s probe window.

        This is prevention, not liveness detection. libcurl answers pings and
        pongs itself and `recv()` never surfaces control frames, so a missing
        pong cannot be observed here. A send failure ends this loop once and
        leaves the failure to `recv()`, which closes the relay normally — no
        retry loop and no extra reconnect.
        """
        while True:
            await asyncio.sleep(interval)
            try:
                await remote.ping(b"")
            except asyncio.CancelledError:
                raise
            except Exception as error:         # noqa: BLE001
                log.warning("ws keepalive stopped: %s", type(error).__name__)
                return

    @asynccontextmanager
    async def ws_connect(self, uri: str, headers: Mapping[str, str]):
        self._hold(nested=True)
        response_headers = BytesIO()
        try:
            # Real socket regression: ten live WebSockets permanently occupy
            # all HTTP handles. A bounded long-lived transport must not consume
            # the document/send/widget pool. Identity and egress stay identical.
            if self._websocket_session is None:
                self._websocket_session = self._new_session(max_clients=10)
            async with self._websocket_session.ws_connect(uri, headers=dict(headers),
                    curl_options={CurlOpt.HEADERFUNCTION: response_headers.write},
                    max_message_size=64 * 1024 * 1024) as remote:
                cookies = [line.split(":", 1)[1].strip() for line in
                    response_headers.getvalue().decode("latin1").splitlines()
                    if line.lower().startswith("set-cookie:")]
                self.jar.learn(cookies, uri)
                keepalive = None
                interval = self.settings.ws_keepalive_seconds
                if interval > 0:
                    keepalive = asyncio.create_task(
                        self._ws_keepalive(remote, interval))
                try:
                    yield remote
                finally:
                    if keepalive is not None:
                        keepalive.cancel()
                        await asyncio.gather(keepalive, return_exceptions=True)
        finally:
            self._release()

    @property
    def sandbox_host(self) -> str:
        return self.settings.sandbox_origin.split("://", 1)[1]

    def cookies(self) -> str:
        """The Cookie header for this account, profile device id included.

        Self-requests (token refresh, limits, probe) must carry the same device
        as proxied traffic: a token obtained under one `oai-did` and used under
        another is exactly the kind of split identity this module exists to
        remove.
        """
        client = self.settings.client
        override = ({"oai-did": client.device_id}
                    if client is not None and client.device_id else None)
        return self.jar.header(override)

    def outbound_headers(self, inbound: Mapping[str, str], method: str,
                         target_origin: str, authorization: str | None = None,
                         claim_origin: str | None = None,
                         credentials: bool = True) -> dict[str, str]:
        """Inbound request headers -> the headers upstream should see.

        Everything is forwarded as the browser sent it except `Host` and
        `Cookie`, which describe the destination and the session and therefore
        must differ. `Origin` and `Referer` are rewritten *only if present*: a
        browser sends neither on a top-level navigation, and inventing them would
        be a header a real Chrome would not produce.

        `target_origin` is where the request goes; `claim_origin` is what it says
        about itself. They are the same thing for the account's own upstream and
        differ for an alternate one — the ad sync on `bzr.openai.com` is reached
        through us, but the browser that really talks to it is on chatgpt.com, and
        that host checks. Measured on it, same request, only the Origin changing:

            (no Origin)                    403
            Origin: https://chatgpt.com    400   <- accepted, body was empty
            Origin: https://bzr.openai.com 403
            Origin: https://<our host>     403

        The credential bundle is ours, never the browser's — that keeps the
        session deterministic and stops a user smuggling state out of the pool.
        """
        claim = claim_origin or target_origin
        headers: dict[str, str] = {}
        for name, value in inbound.items():
            lowered = name.lower()
            if lowered in HOP_BY_HOP or lowered in REQUEST_DROP:
                continue
            headers[name] = value
        if not credentials:
            # **另一个主机不该收到这个号的任何凭据。** 浏览器自己带来的
            # Cookie/Authorization 也一并去掉；它们描述的是我们，不是目的地。
            for name in [key for key in headers
                         if key.lower() in ("cookie", "authorization")]:
                del headers[name]

        # **槽位号对外只呈现一个客户端。** 乘客只提供 prompt；UA、设备号、
        # 语言、client hints 都来自这个号的档案（见 `identity.py` 的实测理由）。
        #
        # **没有 `client` 档案的号不走这里**：它们保持已上线的旧行为（Firefox
        # 指纹的号换 UA、去 sec-ch，其余头照旧转发），滚动发布期间不会突然变样。
        #
        # **不碰 `Accept-Encoding`**：覆盖它把 200 变成过 403（见上面
        # `REQUEST_DROP` 的注释）。
        client = self.settings.client
        if client is not None and credentials:
            identity.apply_headers(headers, client, self.settings.user_agent,
                                   self.jar.get("oai-did"))
        elif (self.settings.fingerprint.startswith("firefox")
              and self.settings.user_agent):
            for name in [key for key in headers
                         if key.lower().startswith("sec-ch-")
                         or key.lower() == "user-agent"]:
                del headers[name]
            headers["User-Agent"] = self.settings.user_agent

        headers["Host"] = target_origin.split("://", 1)[1]
        # 档案里的设备号同时写进 cookie：上游读的是 cookie 里的 `oai-did`，
        # 头和 cookie 说两个设备等于没有统一。
        device = ({"oai-did": client.device_id}
                  if client is not None and client.device_id else None)
        if credentials:
            # Official UI preference, independent of the captured device locale.
            # Override only on this outbound request; never mutate the account
            # jar/profile or export cookies to credential-free resource hosts.
            preferences = dict(device or {})
            if target_origin.rstrip('/') == self.settings.upstream_origin.rstrip('/'):
                preferences["oai-locale"] = "zh-CN"
            headers["Cookie"] = self.jar.header(preferences)
        # Preserve the captured device language; the UI cookie above selects
        # Chinese independently. Remove case variants before applying one header:
        # two Accept-Language headers are not a request a real client sends.
        for name in [key for key in headers if key.lower() == "accept-language"]:
            del headers[name]
        headers["Accept-Language"] = (
            (client.locale if client is not None else "")
            or self.settings.locale)
        if authorization and credentials:
            # Whatever the browser sent is replaced outright. It holds only a
            # stand-in, so the real token never leaves this process.
            headers["Authorization"] = authorization
        if not any(key.lower() == "user-agent" for key in headers):
            headers["User-Agent"] = self.settings.user_agent

        # On a safe method `Origin` is a fetch-mode artifact, not an assertion:
        # the browser attaches it to a plain GET only because Vite's
        # `crossorigin` module preloads force CORS mode. Forwarding it earns a
        # 400 from the asset host — measured on this account, same URL, 400 with
        # and 200 without. On a write it is a real same-origin claim, so it is
        # rewritten and passed on.
        def inbound_header(name: str) -> str:
            """Look one up without caring about case.

            Starlette's `Headers` is case-insensitive, but HTTP/2 delivers header
            names lowercased and this mapping can arrive as a plain dict from
            anywhere. Reading `inbound["Origin"]` off that silently finds nothing,
            and the failure is invisible: `Origin` merely stops being rewritten,
            which is exactly the cross-origin claim the comment above explains.
            """
            lowered = name.lower()
            for key, value in inbound.items():
                if key.lower() == lowered:
                    return value
            return ""

        if inbound_header("origin") and method.upper() not in ("GET", "HEAD"):
            headers["Origin"] = claim
        referer = inbound_header("referer")
        if referer:
            parts = urlsplit(referer)
            headers["Referer"] = (
                claim + (parts.path or "/")
                + (f"?{parts.query}" if parts.query else "")
            )
        return strip_internal(headers)

    @observe_open
    async def open(self, *, method: str, url: str, headers: Mapping[str, str],
                   body: bytes, learn: bool = True) -> Upstream:
        # 一个号上的每一次出网都记一行（**顺序**才是关键：这一跳拿到的会话
        # 会决定下一跳是不是登录态，实测过）。只记形状：第几跳、什么路径、
        # 带没带 bearer、回什么码。
        import random
        from . import upload_flow
        target = urlsplit(url)
        check = ((lambda: upload_flow.check(self)) if method == 'POST'
                 and target.netloc == self.upstream_host
                 and target.path.lstrip('/') in upload_flow.CREATE else None)
        self._seq += 1
        # Serialise outbound chat/API requests on a per-account basis.
        # Telemetry and upload paths use separate sessions and are excluded.
        is_telemetry = (target.netloc == self.upstream_host
                        and target.path in ('/ces/v1/rgstr', '/ces/v1/telemetry/intake'))
        from . import upload_flow as _uf
        is_upload = (method in ("POST", "PUT")
                     and target.netloc == self.upstream_host
                     and (_uf.api(target.path) or _uf.blob(url) if hasattr(_uf, 'blob') else _uf.api(target.path)))
        # Serialised path: acquire the lock, jitter, dispatch, and release the
        # lock as soon as the response *headers* arrive (before streaming the
        # body).  This means the next queued request can start while the
        # previous one's body is still being consumed by the caller — which is
        # the right trade-off: headers arriving is enough to know the upstream
        # accepted the request, and body streaming for a conversational SSE
        # response can take tens of seconds.
        if not is_telemetry and not is_upload:
            async with self._serial_lock:
                await asyncio.sleep(
                    random.uniform(self._SERIAL_JITTER_MIN, self._SERIAL_JITTER_MAX))
                self._hold(nested=True)
                try:
                    response = await transport_timing.request(
                        self._transport(url, method),
                        before_dispatch=check, method=method, url=url,
                        headers=dict(headers), data=body if body else None,
                        stream=True, allow_redirects=False, discard_cookies=True)
                except BaseException:
                    self._release()
                    raise
                # Lock is released here — headers received, body streams freely.
            try:
                upstream = Upstream(response, self.jar if learn else None,
                                    self._release, url)
            except BaseException:
                try:
                    await response.aclose()
                finally:
                    self._release()
                raise
        else:
            # Telemetry and upload bypass the serial lock.
            self._hold(nested=True)
            try:
                response = await transport_timing.request(
                    self._transport(url, method),
                    before_dispatch=check, method=method, url=url,
                    headers=dict(headers), data=body if body else None,
                    stream=True, allow_redirects=False, discard_cookies=True)
            except BaseException:
                self._release()
                raise
            try:
                upstream = Upstream(response, self.jar if learn else None,
                                    self._release, url)
            except BaseException:
                try:
                    await response.aclose()
                finally:
                    self._release()
                raise
        log.info("up#%d %s %s -> %s (bearer=%s)", self._seq, method,
                 urlsplit(url).path or "/", upstream.status,
                 "yes" if any(k.lower() == "authorization" for k in headers) else "no")
        return upstream

    def public_headers(self, inbound: Mapping[str, str], target_origin: str) -> dict[str, str]:
        """Headers for a host that is not the account's: the browser's own,
        minus everything that names us or the account.

        No `Cookie` and no `Authorization` at all. The request is for a public
        file, and the account's session has no business arriving at a host it
        was never issued for.
        """
        headers = {name: value for name, value in inbound.items()
                   if name.lower() not in HOP_BY_HOP and name.lower() not in REQUEST_DROP}
        headers["Host"] = target_origin.split("://", 1)[1]
        if not any(key.lower() == "user-agent" for key in headers):
            headers["User-Agent"] = self.settings.user_agent
        return headers

    @leased
    async def limits(self, path: str, field: str) -> dict[str, dict]:
        """The account's allowances, as upstream reports them.

        A call the mirror makes for itself rather than on behalf of a request:
        the seat split needs a number that the browser must not be shown
        unmodified, so it is read here, where the real token already is.
        """
        token = await self.access_token()
        response = await self._session.post(
            f"{self.settings.upstream_origin}/{path}",
            headers={
                "Cookie": self.cookies(),
                "Authorization": f"Bearer {token}" if token else "",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": self.settings.user_agent,
                "Originator": self.settings.originator or "chatgpt.com",
                "Accept-Language": self.settings.locale,
            },
            json={},
        )
        self._learn(response, f"{self.settings.upstream_origin}/{path}")
        body = response.json() or {}
        rows = body.get(field) or []
        return {
            str(row.get("feature_name")): {
                "remaining": int(row.get("remaining") or 0),
                "reset_after": row.get("reset_after"),
            }
            for row in rows
            if isinstance(row, dict) and row.get("feature_name")
        }

    @leased
    async def work_usage(self) -> dict | None:
        """The account's rolling usage windows, as `/wham/usage` reports them.

        This is a **percentage** window, not a count: there is no number in it
        to divide, so the per-seat split is an estimate (`quota.WorkUsage`).
        Read here, where the account's real token already is — the browser must
        never see the account's own consumption unmodified.

        Returns the response document, or None when upstream refuses or answers
        something that is not an object. The caller keeps its last known value
        rather than inventing one.
        """
        token = await self.access_token()
        response = await self._session.get(
            f"{self.settings.upstream_origin}/backend-api/wham/usage",
            headers={
                "Cookie": self.cookies(),
                "Authorization": f"Bearer {token}" if token else "",
                "Accept": "application/json",
                "User-Agent": self.settings.user_agent,
                "Originator": self.settings.originator or "chatgpt.com",
                "Accept-Language": self.settings.locale,
            },
        )
        self._learn(response, f"{self.settings.upstream_origin}/backend-api/wham/usage")
        if response.status_code != 200:
            log.warning("wham/usage answered %s; keeping the last known window",
                        response.status_code)
            return None
        try:
            body = response.json()
        except Exception as exc:                          # noqa: BLE001
            log.warning("wham/usage body unreadable (%s); keeping the last known window",
                        type(exc).__name__)
            return None
        return body if isinstance(body, dict) else None

    @leased
    async def access_token(self) -> str:
        """The real token. The browser never receives this one.

        It is refreshed by asking upstream for the session with our own cookie
        bundle — the same exchange the frontend does, just done here so the
        result can stay server-side.
        """
        async with self._token_lock:
            now = time.time()
            if self._token and now < self._expires_at - TOKEN_MARGIN_SECONDS:
                return self._token
            # A failed refresh must not turn into one upstream call per request.
            if now < self._next_try:
                return self._token
            try:
                response = await self._session.get(
                    f"{self.settings.upstream_origin}/api/auth/session",
                    headers={
                        "Cookie": self.cookies(),
                        "Accept": "application/json",
                        "User-Agent": self.settings.user_agent,
                        "Originator": self.settings.originator or "chatgpt.com",
                    },
                )
                data = response.json() or {}
                _learn_session(self.jar,
                    [value for name, value in _header_pairs(response) if name.lower() == "set-cookie"],
                    f"{self.settings.upstream_origin}/api/auth/session", data)
                token = ((data.get("accessToken") or "")
                         if isinstance(data, dict) and not data.get("error") else "")
                # **这一发的 Set-Cookie 不能丢。** 上游经常在这里同时把会话
                # cookie 换新，而这条路径是直连的（不走 `open`），所以以前只有
                # 被代理的响应才教给 jar。实测的后果要用分钟计：冷启动时采来的
                # cookie 旧了，第一发换不出令牌 → 静默地不带令牌继续（下面那条
                # 取舍）→ 上游给一份**降级文档**（页面能开、侧栏在、输入框永远
                # 挂不起来，客户端还不报错）→ 直到那份文档把新 cookie 教会 jar，
                # 60 秒后的下一发才换得出令牌。
            except Exception as exc:                      # noqa: BLE001
                log.warning("token refresh failed: %s", exc)
                token = ""
            if _usable(token, time.time()):
                self._token = token
                self._expires_at = _exp_of(token) or (time.time() + TOKEN_FALLBACK_TTL)
            else:
                # Refreshed into an expired token, or into nothing at all. Carry
                # on **without** one: the cookie still authenticates (measured),
                # and stamping it would turn every request into a 401.
                #
                # 但「不带令牌继续」在**文档**上是错的，而且它是静默的：实测不带
                # 令牌的那一发，上游给的是降级文档——输入框永远挂不起来。所以这条
                # 分支必须出声，否则下一次还是只能靠比对两份文档才能发现。
                log.warning(
                    "token refresh gave nothing usable (%s); asking upstream "
                    "without a bearer for the next %d seconds",
                    "an empty answer" if not token else "an expired token",
                    REFRESH_RETRY_SECONDS)
                self._token = ""
                self._expires_at = 0.0
                self._next_try = time.time() + REFRESH_RETRY_SECONDS
            return self._token

    @leased
    async def prime(self) -> None:
        """把自己认出来——**在建好之后、服务任何请求之前**。

        为什么必须有这一跳：冷启动时采来的那份 cookie 是旧的。实测的形状是
        `/api/auth/session` 第一发回一个空的 accessToken，**同时下发一份新的
        cookie**；带着它再来一次就换得出来。所以在这里把两次都做完，而不是让
        第一位乘客去撞那一发——那一发没有令牌，而上游对没有令牌的文档给的是
        降级页（输入框挂不起来，客户端不报错，看起来像「站点坏了」）。

        失败不算错：`access_token` 自己会退到「没有令牌也用」，这里只是把那个
        过程提前到还有人看得见之前。
        """
        if await self.access_token():
            return
        self._next_try = 0.0            # 刚才那一发（如果带了 cookie）已经教会我们了
        await self.access_token()

    def _loaded_credential_version(self) -> int | None:
        """这条连接实际加载的是哪一版凭据；不知道就返回 None。

        控制面（`control/mirror_control/health.py` 的 `stale_credential`）要回答
        的问题是：一次「上游说匿名」的回答，到底是这个号真的没了，还是镜像手里
        还是旧凭据？只有探针明确报出**比控制面最新版更旧**的版本号，那次匿名才
        能归到旧凭据头上，而不是判成死号。

        版本号不读配置，也不读池子记录里「现在写着多少」——那些都可能在本连接
        建好之后变过，回答的就不是**这条连接**加载了什么。`Pool._build` 建连接
        时把 `Account.version` 写进 `CheckpointJar.identity`，而凭据版本一变池子
        就重建连接，所以那个记号才是本连接实际加载的那一版（`binding_version`
        是服务配置版本，不是凭据版本，不能拿错）。

        单号/无状态目录形态没有这个记号。此时**不输出字段**，而不是填 0：
        控制面把缺字段当「不知道」，而 0 会被当成一个真实的旧版本。
        """
        identity = getattr(self.jar, "identity", None)
        if not isinstance(identity, dict):
            return None
        version = identity.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version <= 0:
            return None
        return version

    @leased
    async def probe(self) -> dict:
        observation = {
            'account_id': self.settings.account_id, 'page': 0, 'api': 0,
            'signed_in': False, 'challenge': False, 'exit_ip': '', 'bytes': 0,
            'error': '', 'identity_verified': False,
            'identity_state': 'unverified', 'tier_state': 'unverified',
            'probe_stage': 'page',
            # 这次 `/me` 有没有带上可用的 Bearer。初始为 False：任何在 `/me`
            # 拿到回答之前就结束的探测（传输失败、超时）都不算「带了」。
            'bearer': False,
        }
        # 「加载的是哪一版凭据」在探测开始前就是已知事实，超时也应如实带走。
        credential_version = self._loaded_credential_version()
        if credential_version is not None:
            observation['credential_version'] = credential_version
        try:
            async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                return await self._probe(observation)
        except TimeoutError:
            observation.update(probe_timeout=True, error='probe_timeout')
            return observation

    async def _probe(self, base: dict) -> dict:
        """三条只读的请求，回答「这个号现在怎么样」。

        **放在这里，而不是另写一个体检脚本。** 一个号就是这三样东西：
        它自己的 cookie 罐、它的出口、它的 UA/指纹。另写一个客户端等于
        量的**是另一个东西**——2026-10-16 的教训：只给会话令牌、UA 留空时，
        镜像会把模板里的真 Chrome UA 顶上去（乘客那一路是好的），而体检工具
        只能发一个裸 `Mozilla/5.0`，上游把它当机器人回一个匿名页。于是同一个号
        镜像说能用、体检说死了，而两边给出的结论相反时运营没法判断。

        判据沿用 `carpool/fleet_health.py` 量出来的那条：**页面里有没有账号
        自己的东西**（`email` / `planType` / `id":"user-`）。试过的三种写法
        （带 bearer 问 `/backend-api/me`、问会话端点能不能换出令牌、找页面里的
        `logged-out` 字符串）都在那份文档里写了为什么是错的。

        `/backend-api/me` 这一发只用来区分**软限流**：页面匿名、但 API 答 200，
        说明会话还活着，只是文档那一趟被降级了——不能因此判成「会话死了」。
        身份 API 使用正常请求链路维护的有效 Bearer：cookie-only 的 `/me`
        也可能返回匿名 200，不能拿它当成身份验证结果。令牌复用现有缓存与
        刷新退避，既不使用配置中可能过期的 token，也不另加重复探测。

        返回里额外给两件调用方无法从既有字段自行推断的事实，且**只增不改**：
        `bearer` 是这一发 `/me` 是否真的带了可用令牌（布尔）；`credential_version`
        是这条连接实际加载的凭据版本（整数，不知道时不出现该字段）。

        不抛异常：探活失败是一个结论，不是一个要炸掉调度器的错误。
        """
        origin = self.settings.upstream_origin.rstrip("/")
        headers = {
            "Cookie": self.cookies(),
            "User-Agent": self.settings.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": self.settings.locale,
            "Originator": self.settings.originator or "chatgpt.com",
        }
        try:
            page = await self._session.get(f"{origin}/", headers=headers)
        except Exception as exc:                      # noqa: BLE001
            # 传输层的事（代理、DNS、TLS、超时）。调用方要把它和「号死了」
            # 分开：一个是换出口，一个是换凭据。
            base["error"] = f"page_transport {type(exc).__name__}"
            return base

        self._learn(page, f"{origin}/")
        base["page"] = int(page.status_code)
        base["bytes"] = len(page.content or b"")
        text = page.text or ""
        base["signed_in"] = _signed_in(text)
        base.update(probe_metadata(text, self.settings.client, self.jar))
        # Cloudflare 的挑战页。它和「号被风控」不是一回事：换一个出口就能过，
        # 而重新采凭据没有用。只在前几 KB 里找——挑战页很短，而把整份
        # 600 KB 的文档都扫一遍不值得。
        head = text[:4000].lower()
        base["challenge"] = int(page.status_code) in (403, 429) and (
            "cf-challenge" in head or "challenge-platform" in head
            or "just a moment" in head)

        try:
            base['probe_stage'] = 'token'
            token = await self.access_token()
            api_headers = {**headers, "Accept": "application/json"}
            if token:
                api_headers["Authorization"] = "Bearer " + token
            base['probe_stage'] = 'identity'
            me = await self._session.get(
                f"{origin}/backend-api/me",
                headers={**api_headers, "Cookie": self.cookies()},
            )
            self._learn(me, f"{origin}/backend-api/me")
            base["api"] = int(me.status_code)
            # **这次 `/me` 实际带没带令牌，是它自己回答的问题。** 判据是这一发
            # 真正发出去的请求头，不是「配置里有 token」，也不是「池子记录里有
            # token」：`access_token()` 刷新失败时会把 token 置空，而 cookie-only
            # 的 `/me` 也可能答 200（匿名）。公益站分类器据此区分「结论不明」
            # （页面登录、但这次根本没带令牌）和「身份真的没通过」（明确带了
            # 令牌仍匿名）——没有这个字段，前者只能被误读成后者。
            base['bearer'] = bool(api_headers.get('Authorization'))
            # A rendered signed-in page is not identity proof. Guest /me may
            # also return 200. Only persist booleans and plan, never the email.
            base['identity_verified'] = False
            try:
                person=me.json()
                if not isinstance(person, dict):
                    raise ValueError('identity_schema')
                if (person.get('email') and person.get('id')
                        and not str(person['id']).startswith('ua-')):
                    base['identity_state'] = ('verified' if
                        person.get('account_id', self.settings.account_id) == self.settings.account_id
                        else 'account_mismatch')
                elif str(person.get('id', '')).startswith('ua-'):
                    base['identity_state'] = 'anonymous'
                else:
                    base['identity_state'] = 'identity_missing'
                base['probe_stage'] = 'plan'
                check=await self._session.get(
                    f'{origin}/backend-api/accounts/check/v4-2023-04-27',
                    headers={**api_headers,'Cookie':self.cookies()})
                self._learn(check,f'{origin}/backend-api/accounts/check/v4-2023-04-27')
                base['plan_status'] = int(check.status_code)
                if check.status_code != 200:
                    base['plan_error'] = 'upstream_http'
                    raise ValueError('plan_unverified')
                payload = check.json()
                entries = payload.get('accounts') if isinstance(payload, dict) else None
                if not isinstance(entries, dict):
                    base['tier_state'] = 'schema_unknown'
                    raise ValueError('plan_schema')
                # Never guess another account from the same user: the selected
                # upstream account must match the recorded owner exactly.
                entry=entries.get(self.settings.account_id,{})
                if not isinstance(entry, dict):
                    base['tier_state'] = 'schema_unknown'
                    raise ValueError('account_schema')
                plan=entry.get('account',{}).get('plan_type') or entry.get('entitlement',{}).get('subscription_plan')
                base['plan_type']=plan if plan in ('guest','free','plus','pro') else ''
                base['tier_state'] = ('account_missing' if not entry else
                    'verified' if plan in ('plus', 'pro') else
                    'not_paid' if plan in ('guest', 'free') else 'plan_unknown')
                base['identity_verified']=bool(me.status_code==200 and check.status_code==200
                    and base['identity_state'] == 'verified'
                    and entry and plan in ('plus','pro'))
            except Exception:
                base['identity_verified']=False
                base.setdefault('plan_error', 'plan_probe_failed')
        except Exception as exc:                      # noqa: BLE001
            base["error"] = f"api_transport {type(exc).__name__}"
            return base

        try:
            base['probe_stage'] = 'egress'
            trace = await self._session.get(
                f"{origin}/cdn-cgi/trace",
                headers={**headers, "Cookie": self.cookies(), "Accept": "text/plain"},
            )
            self._learn(trace, f"{origin}/cdn-cgi/trace")
            for line in (trace.text or "").splitlines():
                if line.startswith("ip="):
                    base["exit_ip"] = line[3:].strip()[:64]
                    break
        except Exception:                             # noqa: BLE001
            # 出口 IP 只是锦上添花（漂移检测用）。问不到不影响前两条的结论。
            pass
        base['probe_stage'] = 'complete'
        return base

    def _learn(self, response, url):
        self.jar.learn([v for k, v in _header_pairs(response) if k.lower() == "set-cookie"], url)

    def _hold(self, nested=False):
        owner = current.get()
        borrowed = nested and ((owner is not None and owner.active and self in owner.gates)
                               or any(g is self and active for g, active in _operations.get()))
        if self._closed or (not self._accepting and not borrowed):
            raise RuntimeError("account connection retired")
        self._leases += 1
        self._drained.clear()

    def _release(self):
        self._leases -= 1
        if self._leases == 0:
            self._drained.set()

    def retire(self):
        self._accepting = False
        if self._retirement is None:
            async def drain():
                while self._leases:
                    await self._drained.wait()
                await self.aclose()
            self._retirement = asyncio.create_task(drain())

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._retirement is not None and self._retirement is not asyncio.current_task():
            self._retirement.cancel()
            await asyncio.gather(self._retirement, return_exceptions=True)
        try:
            await self._session.close()
        finally:
            if self._telemetry_session is not None:
                await self._telemetry_session.close()
            if self._websocket_session is not None:
                await self._websocket_session.close()
            if self._upload_session is not None:
                await self._upload_session.close()
            for session in (self._static_session, self._runner_session, self._sandbox_session):
                if session is not None:
                    await session.close()
