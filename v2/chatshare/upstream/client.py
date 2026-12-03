"""出网点：全系统唯一碰网络的地方。

职责边界（方案 1.4）：
  * **只有这里能建连接**。调用方拿到闸口给的 Lease，把出口、指纹、请求内容交给它，
    自己见不到 curl_cffi，也挑不了出口。
  * **结果要如实分类**：把上游的回答翻译成闸口的 Outcome（ok / rate_limited /
    challenge / auth_failed / upstream_error / network_error），并把上游给的
    Retry-After 解析成秒数交给闸口。分类依据写在下面对应的注释里。
  * 不吞异常、不做兜底：连接失败就抛，让调用方按 network_error 记账；没有出口就拒绝
    出门，而不是悄悄直连——旧系统有 15 个模块各自建连接，这是要根治的那个病。

旧系统踩过的坑（搬过来，不照抄结构）：
  * curl_cffi 的 AsyncSession 绑定创建它的那个事件循环，跨循环复用会报
    "attached to a different loop"——连接池按循环隔离，测试里每次 asyncio.run
    都是一条新循环。
  * 每次请求重建连接要多花约 1.2 秒握手——会话按账号池化，keep-alive 连接跨请求存活。
  * 画像字段（screen/canvas/webgl…）绝不能进请求头——出网头一律走
    fingerprint.header_fields 的白名单。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from typing import AsyncIterator, Mapping

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from chatshare.errors import AccountMisconfigured, AccountUnavailable, ChatShareError
from chatshare.upstream import credentials
from chatshare.upstream.fingerprint import header_fields
from chatshare.upstream.gate import Lease, Outcome

# 连接超时（代理握手慢是常态）；读超时非流式给 75 秒，流式给 10 分钟——
# 一条消息可能是长回答，读超时只用来兜死连接，不是用来催上游。
CONNECT_TIMEOUT = 15.0
READ_TIMEOUT = 75.0
STREAM_READ_TIMEOUT = 600.0

# 正文只嗅前 4KB：错误分类需要的信息都在开头，而 200 的正文可能是整段生成结果。
SNIFF_LIMIT = 4096

# 上游在正文里自报的错误代码。账号级的问题比状态码更准：
# 401/403 有时只是壳，真正的原因写在 error.code 里。
_AUTH_MARKERS = frozenset({
    "account_deactivated", "account_unavailable", "token_expired", "invalid_grant",
    "unauthorized",
})
_CHALLENGE_MARKERS = frozenset({"turnstile_required", "arkose_required"})


class UpstreamNetworkError(ChatShareError):
    """连不上上游：DNS、连接被拒、代理失败、超时。

    这是**网络**的问题，不是账号的问题，所以调用方要按 network_error 记账——
    闸口对它的处理是只记事件、不改状态卡：一次网络抖动不该让所有用户换一遍号。
    """


# ---------------------------------------------------------------------------
# 连接池
# ---------------------------------------------------------------------------
# 键里带 account_id：同一个出口可能挂着 3 个号（方案 4.7），共用一条连接会让 cookie
# 和连接在号之间串味。一号一条连接，上游看到的也才是一台设备在用这个号。
_sessions: dict[tuple[str, str, str], dict] = {}
_lock = threading.Lock()


def _session(account_id: str, egress_url: str, impersonate: str) -> AsyncSession:
    key = (account_id, egress_url, impersonate)
    loop = asyncio.get_running_loop()
    with _lock:
        entry = _sessions.get(key)
        if entry is not None and entry["loop"] is not loop:
            # 上一个持有者的事件循环已经结束，这条连接不能再用
            _sessions.pop(key, None)
            entry = None
        if entry is None:
            entry = {
                "session": AsyncSession(
                    proxies={"http": egress_url, "https": egress_url},
                    impersonate=impersonate,
                ),
                "loop": loop,
            }
            _sessions[key] = entry
    return entry["session"]


async def close_sessions() -> None:
    """关闭连接池里属于当前事件循环的会话；已死循环里的条目直接丢弃。

    退出时与测试收尾用。生产是单循环单进程，等价于「全部关掉」。
    """
    loop = asyncio.get_running_loop()
    closing = []
    with _lock:
        for key, entry in list(_sessions.items()):
            if entry["loop"] is loop:
                closing.append(entry["session"])
                _sessions.pop(key, None)
            elif entry["loop"].is_closed():
                _sessions.pop(key, None)
    for session in closing:
        await session.close()


def _seed_cookies(session: AsyncSession, cookies: dict[str, str], url: str) -> None:
    """把凭据放进会话的 cookie jar，让 jar 成为**唯一的整包记录**。

    jar 会把上游响应里 `Set-Cookie` 的东西自动收进来（`cf_clearance`、`oai-did` …），
    所以我们把凭据也放进去，jar 里就是「这个号现在该带的全部 cookie」，
    `jar_of()` 直接快照它。

    **域从请求 URL 上取，不写死 `chatgpt.com`**：上游地址是可配的
    （`CHATGPT_BASE_URL`），写死等于换一个上游地址就静默不带 cookie——
    而「没带 cookie」和「上游拒绝」在日志里长得一模一样。
    """
    host = urlsplit(url).hostname or ""
    if not host:
        return
    for name, value in cookies.items():
        with contextlib.suppress(Exception):
            session.cookies.set(name, value, domain=host, path="/")


def _outgoing_cookie(session: AsyncSession, base: Mapping[str, str]) -> str:
    """把这一枪该带的 Cookie 头拼出来。

    **不能用「把 cookie 放进 jar、让库自己拼」那条路**：实测 curl_cffi 在
    「代理 + impersonate」这条路上**不会**把 jar 里的 cookie 附到请求上
    （响应里的 `Set-Cookie` 它会收进 jar，但发的时候不带上）。所以这里显式拼，
    而且顺序是**凭据覆盖 jar**——我们自己存的那条是权威，
    上游偶尔会在响应里回一个空的同名 cookie 来清会话。

    这条是整包能不能带上去的唯一一处，改它之前先跑
    `tests/rule/test_client.py` 里那组 cookie 测试。
    """
    merged = {str(k): str(v) for k, v in session.cookies.items()}
    merged.update(base)
    return "; ".join(f"{name}={value}" for name, value in merged.items() if value)


def jar_of(account_id: str) -> dict[str, str]:
    """这个账号的连接池里**当前**积累下来的 cookie（给快照任务用）。

    只读，不清空：清空等于把上游刚给的放行票据扔了，而它是下一枪能不能过的关键。
    """
    out: dict[str, str] = {}
    with _lock:
        entries = [e for key, e in _sessions.items() if key[0] == account_id]
    for entry in entries:
        try:
            out.update({str(k): str(v) for k, v in entry["session"].cookies.items()})
        except Exception:                                  # noqa: BLE001
            continue
    return out


def known_accounts() -> list[str]:
    """连接池里有会话的账号（快照任务据此知道该保存谁）。"""
    with _lock:
        return sorted({key[0] for key in _sessions})


# ---------------------------------------------------------------------------
# 响应与出网
# ---------------------------------------------------------------------------

@dataclass
class Upstream:
    """一次上游响应。正文与流二选一：stream=False 给 body，stream=True 给 stream。"""

    status: int
    headers: dict[str, str]
    body: bytes | None = None
    stream: AsyncIterator[bytes] | None = None
    _raw: object | None = field(default=None, repr=False)

    def outcome(self, body: bytes | None = None) -> Outcome:
        """把这次响应翻译成闸口的 Outcome。

        流式响应在头部到达时还不知道正文：调用方读过流之后，把看到的那段前缀
        传进来（`outcome(prefix)`）再结算。头部本身就足以定性的情况（429、挑战、
        鉴权失败）不必等正文。
        """
        return classify(status=self.status, headers=self.headers,
                        body=self.body if body is None else body)

    async def aclose(self) -> None:
        """放弃一条还没读完的流。读完的流由 aiter_content 自己关闭。"""
        raw, self._raw, self.stream = self._raw, None, None
        if raw is not None:
            await raw.aclose()


async def _stream_bytes(raw) -> AsyncIterator[bytes]:
    try:
        async for chunk in raw.aiter_content():
            yield chunk
    except RequestException as exc:
        raise UpstreamNetworkError(f"{type(exc).__name__}: {exc}") from exc


async def request(lease: Lease, method: str, url: str, *, headers: Mapping[str, str] | None = None,
                  json_body: dict | list | None = None, body: bytes | None = None,
                  stream: bool = False,
                  timeout: tuple[float, float] | None = None,
                  with_credentials: bool = True) -> Upstream:
    """按租约出网。出口与指纹只来自 lease，调用方给不了也改不了。

    `json_body` 与 `body` 二选一：前者是我们自己构造的 JSON，后者是**原样转发的字节**
    （上传代发用——那是不透明的二进制，解码再编码一次只会把它弄坏）。

    `with_credentials=False` 表示**这一枪不需要身份**（静态资源、上传代发）。默认是 True：
    绝大多数出网都是「以这个号的身份」出去的，忘了带凭据的后果是拿服务器 IP 撞风控，
    而它在日志里和一次普通的请求失败长得一模一样。

    headers 是调用方自己的业务头（Content-Type、sentinel 令牌…）；画像头在它
    之后写入，所以调用方传 user-agent 也盖不掉设备身份。

    网络层失败抛 UpstreamNetworkError（用 network_outcome() 记成 network_error）；
    上游返回 4xx/5xx 不抛，交给 outcome() 分类——状态码是证据，不是例外。
    """
    fingerprint = lease.fingerprint or {}
    impersonate = str(fingerprint.get("impersonate") or "")
    if not impersonate:
        # 没有 impersonate 就等于用 python-curl 的 TLS 握手出门，那是自报家门。
        # 不替它兜底选一个：这是数据完整性问题，要让人看见。
        raise AccountMisconfigured(f"账号 {lease.account_id} 的画像缺少 impersonate，拒绝出网")

    egress_url = str(lease.egress_url or "").strip()
    if "://" not in egress_url:
        # 没有出口就直连上游，等于用服务器 IP 撞风控。宁可拒绝，也不悄悄换个出口。
        raise AccountMisconfigured(f"账号 {lease.account_id} 没有可用出口: {lease.egress_url!r}")

    session = _session(lease.account_id, egress_url, impersonate)
    outgoing = dict(headers or {})
    # **cookie 只由这里构造，调用方给的作废。** 只发一条 session-token 不够：
    # 上游认的是一个**整包**（会话令牌 + 设备身份 + Cloudflare 放行票据），
    # 缺了后两样，一部分请求会被回一张挑战页，而前端把挑战页渲染成匿名态——
    # 表现就是「页面在、发消息毫无反应」。见 `credentials.cookies_of`。
    outgoing.pop("cookie", None)
    outgoing.pop("Cookie", None)
    outgoing.update(header_fields(fingerprint))
    if with_credentials:
        base = credentials.cookies_of(lease.credentials)
        if not base:
            # 一条凭据都没有就别出门。**空手出门不是「一次失败的请求」，是拿服务器
            # IP 去撞风控**——而两者在日志里长得一模一样。宁可在这里拒绝。
            raise AccountUnavailable(
                f"账号 {lease.account_id} 没有任何可用凭据，拒绝出网")
        _seed_cookies(session, base, url)
        outgoing["cookie"] = _outgoing_cookie(session, base)

    if timeout is None:
        timeout = (CONNECT_TIMEOUT, STREAM_READ_TIMEOUT if stream else READ_TIMEOUT)
    try:
        raw = await session.request(method.upper(), url, headers=outgoing, json=json_body,
                                    data=body, stream=stream, timeout=timeout)
    except RequestException as exc:
        raise UpstreamNetworkError(f"{type(exc).__name__}: {exc}") from exc

    response_headers = {str(k).lower(): str(v) for k, v in raw.headers.items()}
    if stream:
        return Upstream(status=raw.status_code, headers=response_headers,
                        stream=_stream_bytes(raw), _raw=raw)
    return Upstream(status=raw.status_code, headers=response_headers, body=raw.content)


# ---------------------------------------------------------------------------
# 结果分类
# ---------------------------------------------------------------------------

def network_outcome(exc: UpstreamNetworkError) -> Outcome:
    """网络层失败的记账口径。"""
    return Outcome("network_error", detail=str(exc)[:200])


# 出口活性探测打的那个地址。**要挑最便宜的**：静态、无鉴权、不会计入任何额度，
# 也不要碰 chat 的接口——探测本身不该在账号历史上留痕。
EGRESS_PROBE_URL = "https://chatgpt.com/favicon.ico"


async def probe_egress(egress_url: str, *, timeout: float = 20.0) -> bool:
    """这个出口还能不能出门。**不涉及任何账号，也不带任何凭据。**

    用它是为了把「出口死了」和「号被限流了」分开：两件事的处置完全不同
    （前者迁移，后者退避），而以前的系统里它们长得一样——都是「请求失败」，
    于是号在 IP 之间乱跳。见 `docs/ALGORITHM_PROXY.md` 开头那两条硬规则。

    连不上 = False；能连上就 True（返回什么状态码无所谓，我们测的是通道）。
    """
    url = str(egress_url or "").strip()
    if "://" not in url:
        return False
    session = AsyncSession(proxies={"http": url, "https": url}, impersonate="chrome")
    try:
        await session.request("GET", EGRESS_PROBE_URL, timeout=timeout)
        return True
    except RequestException:
        return False
    finally:
        with contextlib.suppress(Exception):
            await session.close()


def parse_retry_after(headers: Mapping[str, str] | None) -> int | None:
    """上游 Retry-After → 秒数；没有 / 不可用 → None。

    RFC 9110 的两种合法形式都认：delay-seconds 直接取数，HTTP-date 与当前时间求差
    （日期已过、非法格式一律 None）。向上取整，保证等待时间不小于上游要求的。
    头名大小写不敏感。**不做上限截断**：上游说等多久是它的意思表示，
    要不要改成闸口自己的冷却梯度，是闸口的策略，不是这一层该替它决定的事。
    """
    if not headers:
        return None
    raw = None
    for key, value in headers.items():
        if str(key).strip().lower() == "retry-after":
            raw = value
            break
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)  # IMF-fixdate 是 GMT，无时区按 UTC 解
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return int(math.ceil(seconds))


def _error_code(body: bytes) -> str:
    """从正文里读上游自报的错误代码。读不到就返回空串，不猜。"""
    if not body:
        return ""
    try:
        payload = json.loads(body[:SNIFF_LIMIT])
    except (ValueError, TypeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error", payload)
    if isinstance(error, str):
        return error
    if isinstance(error, dict):
        code = error.get("code") or error.get("type")
        return code if isinstance(code, str) else ""
    return ""


def classify(*, status: int, headers: Mapping[str, str] | None = None, body: bytes = b"") -> Outcome:
    """上游响应 → Outcome。判定顺序就是这里的顺序，每条都写清了依据。

    刻意**不**判定的两件事：
      * 200 里夹带 error 帧（上游真会这么回）——那是这一次生成失败，不是号的健康问题，
        由镜像层按「结果以浏览器为准」处理。
      * 频次类额度（chat_limit / message_cap / 图片额度）——那是套餐额度用尽，
        不是这个号被限流，判成 429 会把一个好好的号冷却掉。
    """
    normalised = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    marker = _error_code(body) if status >= 400 else ""

    # 1) Cloudflare 人机挑战。cf-mitigated 是 Cloudflare 自己的标记头（文档化的），
    #    比状态码可靠：它可能是 403，也可能是 200 + 挑战页。
    if normalised.get("cf-mitigated") == "challenge":
        return Outcome("challenge", detail="cf-mitigated: challenge", status=status)

    # 2) 上游在正文里自报的账号级问题（比状态码更具体，先认它）
    if marker in _CHALLENGE_MARKERS:
        return Outcome("challenge", detail=marker, status=status)
    if marker in _AUTH_MARKERS:
        return Outcome("auth_failed", detail=marker, status=status)

    # 3) 状态码
    if status == 401:
        # 凭据被拒：可能只是令牌过期，闸口按「繁忙 + 续期」处理，不越权判封禁
        return Outcome("auth_failed", detail="401", status=status)
    if status == 403:
        # 403 且没有上面那些标记：账号级的拒绝（停用、地区、权限），按鉴权失败记
        return Outcome("auth_failed", detail="403", status=status)
    if status == 429:
        # 限流。**没有 Retry-After 也是限流**——上游有时不告诉你要等多久，
        # 那就按闸口自己的冷却梯度走，不能因为「没写等多久」就当成成功。
        return Outcome("rate_limited", retry_after=parse_retry_after(headers), status=status)
    if status == 503 and parse_retry_after(headers) is not None:
        # 503 + Retry-After 是上游过载时的排队信号（旧系统前端也是这么认的），
        # 与「服务坏了」区分开：让这个号退避，而不是继续敲。
        return Outcome("rate_limited", retry_after=parse_retry_after(headers), status=status)
    if status >= 500:
        return Outcome("upstream_error", detail=f"{status}", status=status)
    if status >= 400:
        # 4xx 的其余情况是我们的请求有问题，不是这个号的错
        return Outcome("upstream_error", detail=f"{status}", status=status)
    return Outcome("ok", status=status)


# ---------------------------------------------------------------------------
# WebSocket 出网（只给中继用）
# ---------------------------------------------------------------------------
#
# 为什么放在这个文件里：`tests/rule/test_layering.py` 的 `test_只有闸口能建网络客户端`
# 只允许这一个文件导入 curl_cffi。**这不是形式主义**——socket 的 TLS 握手如果不走
# curl_cffi，用的就是 Python 自己的 TLS 栈，指纹和 HTTP 那条路不一致，
# 上游一眼就能看出「同一个号的两种请求来自两种客户端」。
#
# curl_cffi 自带 WebSocket（`AsyncSession.ws_connect`），走的是同一个会话对象，
# 所以出口、代理、impersonate 全都自动一致，不需要再维护第二条出网路径。


class _LeasedSocket:
    """`mirror.sockets.Link` 的实现：包一层 curl_cffi 的 WebSocket。

    只做形状转换，不加策略。「这一帧是什么类型、要不要放过去」由 `mirror.sockets`
    决定——出网层只管把字节收发好。
    """

    def __init__(self, session, context, ws) -> None:
        self._session = session
        self._context = context
        self._ws = ws

    async def send(self, data: str) -> None:
        await self._ws.send(data)

    async def recv(self) -> str | bytes | None:
        """收一帧。返回 ``str``（文本）、``bytes``（二进制）或 ``None``（对端关了）。

        curl_cffi 的 `recv` 回的是 ``(bytes, flags)``，所以这里按 flag 判断类型，
        **不能靠「能不能解码成 utf-8」猜**：一段恰好是合法 UTF-8 的二进制会被认成文本，
        而对端拿到的是被重新编码过的字节。
        """
        from curl_cffi.const import CurlWsFlag

        payload, flags = await self._ws.recv()
        if payload is None:
            return None
        if flags & CurlWsFlag.TEXT:
            return payload.decode("utf-8", errors="replace")
        return payload

    async def close(self, code: int = 1000, reason: str = "") -> None:
        try:
            await self._ws.close(code, reason)
        finally:
            # 退出 `async with` 才会真的把连接与它的 curl 句柄还回去。
            await self._context.__aexit__(None, None, None)
            await self._session.close()


async def connect_socket(lease: Lease, url: str, *,
                         headers: Mapping[str, str] | None = None):
    """按租约开一条到上游的 WebSocket。返回的对象满足 `mirror.sockets.Link`。

    出口与指纹**只来自 lease**，和 HTTP 那条路用的是同一个 `_session`——
    两条出网路径的画像必须一模一样，否则上游看到同一个号有两副面孔。

    握手被上游拒掉（401/403/429…）时 curl_cffi 只抛异常、**拿不到状态码**。
    所以这里如实抛 ``UpstreamNetworkError``，由调用方按 ``network_error`` 记账。
    代价是握手期的限流不计进这个号的账——这是旧系统的行为，不是回归；
    要改进得先确认 curl_cffi 那条路径能不能拿到响应头（`work/websocket-notes.md` 记了这条）。
    """
    fingerprint = dict(lease.fingerprint or {})
    impersonate = str(fingerprint.get("impersonate") or "")
    if not impersonate:
        raise AccountMisconfigured(f"账号 {lease.account_id} 的画像缺少 impersonate，拒绝出网")
    egress_url = str(lease.egress_url or "").strip()
    if "://" not in egress_url:
        raise AccountMisconfigured(f"账号 {lease.account_id} 没有可用出口: {lease.egress_url!r}")

    session = _session(lease.account_id, egress_url, impersonate)
    outgoing = dict(headers or {})
    # 长连接同样要带整包 cookie：它承载的是生成流，缺 cookie 一样会被挑战。
    outgoing.pop("cookie", None)
    outgoing.pop("Cookie", None)
    base = credentials.cookies_of(lease.credentials)
    _seed_cookies(session, base, url)
    outgoing["cookie"] = _outgoing_cookie(session, base)
    outgoing.update(header_fields(fingerprint))
    try:
        context = session.ws_connect(url, headers=outgoing, timeout=CONNECT_TIMEOUT,
                                     allow_redirects=False)
    except Exception as exc:                          # noqa: BLE001
        await session.close()
        raise AccountMisconfigured(f"socket 无法建立: {type(exc).__name__}: {exc}") from exc
    try:
        # 手动进出上下文：连接的寿命由中继决定，不是由这个 `async with` 决定。
        ws = await context.__aenter__()
    except Exception as exc:                          # noqa: BLE001
        await session.close()
        raise UpstreamNetworkError(
            f"socket 握手失败: {type(exc).__name__}: {exc}") from exc
    return _LeasedSocket(session, context, ws)
