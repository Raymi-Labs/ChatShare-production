"""代理核心：把官方页面和接口取回来、清洗、下发。

这一层是 2026-09-30 那次泄漏的修复落地处。旧系统在这里做的是「转发完再想办法
清洗」，而且清洗只覆盖 `backend-api/` 前缀的接口——所以 `/codex` 这种没有任何
名单约束的页面原样漏了出去，带着上游账号可用的登录凭据。

新系统的顺序是反过来的：

    1. 先问放行名单（`allowlist.decide_*`），说不给就到此为止，**连接都不建**
    2. 再按接口名单投影身份（`identity`），凭据无条件清空
    3. 然后改写地址（官方前端把域名写死在代码里，不改用户连不上）
    4. 最后注入页面脚本（`inject`，六项，每项对应一条 PRD）

每一步都在这里收口。**不许任何一个调用方绕过这套顺序自己去转发。**
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Mapping

from chatshare import clock, config
from chatshare.db import Db
from chatshare.errors import AccountUnavailable, Denied, NotFound
from chatshare.mirror import identity, inject, sockets
from chatshare.mirror.allowlist import decide_api, decide_page, file_id_of
from chatshare.upstream import checks, client
from chatshare.upstream.gate import Gate, Kind, Outcome

# 官方前端把域名硬编码在脚本和 JSON 里。这些是要被换掉的写法。
_OFFICIAL_HOSTS = ("https://chatgpt.com", "https://chat.openai.com",
                   "https://www.chatgpt.com")
_OFFICIAL_WSS = ("wss://chatgpt.com", "wss://chat.openai.com")


def rewrite_addresses(text: str, *, chat_origin: str) -> str:
    """把官方域名换成本站聊天域。

    不改的后果是浏览器直接去连官方——**而用户连不上官方，这正是他付费的原因**，
    页面会卡在一个永远不来的请求上。

    按字符串替换是安全的：官方域名是固定的字面量，我们只换这几个。
    旧系统的毛病不是「替换」本身，是它有 25 处散落的替换且没人说得清哪处还在起作用。
    """
    if not chat_origin:
        return text
    for host in _OFFICIAL_HOSTS:
        text = text.replace(host, chat_origin)
    for host in _OFFICIAL_WSS:
        text = text.replace(host, "wss://" + chat_origin.split("://", 1)[-1])
    return text


def _headers_for(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """出网头（**不含 cookie**）。

    只放业务头——**画像头由客户端在之后写入**，所以调用方即使传
    `user-agent` 也盖不掉设备身份（这是客户端的约定，别在这里削弱它）。

    **cookie 不在这里拼**：客户端按租约自己构造整包 cookie（会话令牌 + 上游下发的
    设备身份与放行票据）。以前这里手拼一条 session-token，等于把上游给的其余 cookie
    全扔了——那正是「一部分请求被回挑战页、前端渲染成匿名态」的根因。
    同一个口径写两遍，一定有一份先漂移。
    """
    headers: dict[str, str] = {}
    for key, value in (extra or {}).items():
        low = key.lower()
        # 这几个头必须由服务端决定，客户端传什么都不认。
        if low in ("host", "cookie", "content-length", "accept-encoding",
                   "user-agent", "origin", "referer"):
            continue
        headers[low] = value
    return headers


# 「这一枪本身就在验凭据」的接口。只有它们返回 401/403 才说明**这个号**有问题。
# 目前只有 `/backend-api/me`——它就是问「我是谁」，答不上来只有一个原因。
_CREDENTIAL_SCOPED = ("backend-api/me",)

# 浏览器要 sentinel 令牌的那个路径（`checks.SENTINEL_PATH` 的同一条）。
SENTINEL_PATH = checks.SENTINEL_PATH.removeprefix("/")


def _account_evidence(outcome: Outcome, path: str) -> Outcome:
    """把「这一枪的结论」收窄成「关于这个号的结论」。

    转发的是官方前端的任意一个接口调用。**页面一加载会打二十来个 `backend-api`
    接口，其中一批天生就 401/403**：功能没开、地区不支持、套餐不含——
    `celsius/ws/user`、`gizmos/bootstrap`、`pageConfigs/billing`、
    `aip/first-party/eligibility`、`tpp/default-tab-recommendation` 都是这样，
    官方前端对它们视而不见。

    把它们当成「这个号的凭据死了」，后果是：一次页面加载就能把一辆车判繁忙
    15 分钟，而且二十来个结论在同一秒里互相覆盖，**状态卡在正常与繁忙之间来回跳**，
    用户下一次点击就是「服务繁忙」。实测就是这样。

    作数的三类：
      * 正文里**点了名的**账号问题（`account_deactivated`、`token_expired` …）——
        上游明说了是账号的事；
      * Cloudflare 挑战与限流——它们本来就与具体端点无关；
      * `_CREDENTIAL_SCOPED` 里的接口返回 401/403。
    """
    if (outcome.verdict == "auth_failed" and outcome.detail in ("401", "403")
            and path not in _CREDENTIAL_SCOPED):
        return Outcome("upstream_error",
                       detail=f"{outcome.detail}（端点级，不作账号判定）",
                       status=outcome.status)
    return outcome


# ---------------------------------------------------------------- 页面

@dataclass
class PageResponse:
    """页面或静态资源的应答。

    **body 一律是字节。** HTML 在本模块内编码，静态资源本来就是字节——
    中间倒一手 str 只会多一次可能出错的解码。
    """

    status: int
    body: bytes
    headers: dict[str, str]


async def fetch_page(db: Db, gate: Gate, *, account_id: str, owner_id: str,
                     path: str, exclusive: bool) -> PageResponse:
    """取一个页面。放行名单说不给就不给——**这时候一次网络请求都还没发出**。"""
    decision = decide_page(path, exclusive=exclusive)
    if decision.kind == "deny":
        return PageResponse(404, b"", {})
    origin = _chat_origin(exclusive)
    if decision.kind == "asset":
        # 资源也要换域名。**这一条是线上漏掉的**：页面换了，它加载的 JS 没换，
        # 而官方前端的接口基址是按 `location.origin` 选的——
        # `location.origin===「https://chatgpt.com」||…` 不成立时它改用写死的官方域名，
        # 于是心跳（`/backend-api/sentinel/heartbeat`）直接打到官方去，
        # 跨域预检失败，生成卡死、回答永远是空的。实测就是这样。
        return await fetch_asset(db, gate, account_id=account_id,
                                 path=decision.path, chat_origin=origin)

    url = config.settings.upstream_base + decision.path

    async with gate.use(account_id, "history", user_id=None) as lease:
        try:
            response = await client.request(lease, "GET", url,
                                            headers=_headers_for())
        except client.UpstreamNetworkError as exc:
            await lease.release(client.network_outcome(exc))
            raise
        outcome = response.outcome()
        await lease.release(outcome)

    if outcome.verdict == "challenge":
        # **人机挑战不许当成页面下发。** 它是一张 8.9KB 的 Cloudflare 挑战页，
        # 带 `cf-mitigated: challenge`——而状态码可能是 200，所以「status != 200 就
        # 当失败」挡不住它。以前这张挑战页被原样交给浏览器，前端在里面找不到会话，
        # 就渲染成**匿名态**：页面看着还在，发消息毫无反应。
        # 用户看到的应该是「稍后重试」，不是一具看起来还能用的空壳。
        return _challenge_page()

    if response.status != 200:
        return PageResponse(response.status, b"", {})

    html = (response.body or b"").decode("utf-8", errors="replace")
    mode = "tokens_only" if exclusive else "scrub"
    synthetic = identity.synthetic_identity(owner_id, account_id)

    html = identity.scrub_bootstrap_html(html, mode=mode, identity=synthetic)
    html = rewrite_addresses(html, chat_origin=origin)
    html = inject.inject(html, inject.policy_for(exclusive=exclusive, tier=""))

    return PageResponse(200, html.encode("utf-8"), {
        "content-type": "text/html; charset=utf-8",
        # 页面里有账号身份，任何时候都不许缓存到中间层。
        "cache-control": "no-store, private",
    })


def _chat_origin(exclusive: bool) -> str:
    original = config.settings.chat_origins
    return original.get("pro" if exclusive else "plus") or ""


async def _sentinel_for_browser(gate: Gate, *, account_id: str, owner_id: str,
                              kind: Kind) -> "ApiResponse":
    """用这个号的租约去上游要一个 sentinel 令牌，原样交给浏览器。

    交给浏览器的东西里没有凭据——只有一个一次性的挑战令牌（它绑在账号会话上，
    但用户手里没有会话 cookie 也没有 access token，拿不到别的东西）。
    """
    async with gate.use(account_id, kind, user_id=owner_id) as lease:
        body, outcome = await checks.browser_chat_requirements(
            lease, config.settings.upstream_base)
        await lease.release(outcome)

    if body is None:
        # 拿不到令牌就别让前端带着空的去发——那只会得到一次「请求被拒」，
        # 而用户看到的是「发消息没反应」。说清楚是稍后重试。
        return _json_response(503, "请稍后重试")
    return ApiResponse(200, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                       {"content-type": "application/json; charset=utf-8",
                        "cache-control": "no-store"})


def _challenge_page() -> "PageResponse":
    """上游回了人机挑战时给用户看的东西。

    **不是**把挑战页转过去，也不是留一个空白页：前者的前端在挑战页里找不到会话，
    会渲染成匿名态（看着像能用、其实发不出话）；后者让人以为我们挂了。
    给一个会说人话的 503，浏览器会如实显示。

    挑战的冷却由闸口记（`challenge` 事件 → 账号与出口一起冷），
    所以紧接着的下一次请求会正常走到「服务繁忙」，用户不必理解挑战这回事。
    """
    body = (
        "<!doctype html><meta charset=\"utf-8\">"
        "<title>请稍后重试</title>"
        "<body style=\"font:16px/1.7 system-ui;padding:48px;text-align:center\">"
        "<h2>请稍后重试</h2>"
        "<p>这台服务器上的会话正在被验证，通常一分钟内恢复。<br>"
        "刷新页面即可，不用重新购买。</p></body>"
    ).encode("utf-8")
    return PageResponse(503, body, {"content-type": "text/html; charset=utf-8",
                                    "cache-control": "no-store",
                                    "retry-after": "60"})


# ---------------------------------------------------------------- 静态资源

# 官方前端一次要下约 387 个文件、7.4MB。这些是**构建产物，同一份发给所有人**——
# 不含账号身份，所以可以缓存、可以共用。
#
# 老系统把这份缓存存在磁盘上（332MB，按内容哈希命名），但**字节仍然由应用进程
# 亲自读盘、压缩、发出去**，和用户聊天用的 API 请求排在同一个队里。忙时排队
# 850 毫秒，很大一部分就是被它们堵的。方案 6.4 要求把字节交给 Nginx 直接发。
#
# 这一版先把缓存落在磁盘上（应用仍然发字节），Nginx 那一步在部署时接上。
ASSET_CACHE_DIR = "assets"


def _asset_headers(content_type: str) -> dict[str, str]:
    """静态资源可以长期缓存：它是按内容哈希命名的构建产物，改了文件名就会变。"""
    return {"content-type": content_type,
            "cache-control": "public, max-age=31536000, immutable"}


def _asset_key(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()


def _asset_paths(path: str) -> tuple[Path, Path]:
    root = config.settings.data_dir / ASSET_CACHE_DIR
    key = _asset_key(path)
    return root / key[:2] / key, root / key[:2] / (key + ".type")


# 要换域名的资源类型。**二进制不换**：图片、字体里不会有官方域名，对着几 MB 的
# 二进制做字符串替换纯属浪费。JS 必须换——接口基址就写在里面。
_REWRITABLE_TYPES = ("javascript", "json", "text/css", "text/html", "text/plain", "xml")


def _maybe_rewrite_asset(body: bytes, content_type: str, chat_origin: str) -> bytes:
    """按需把资源里的官方域名换成本站聊天域。换的是**下发的字节**，缓存里留原样。"""
    if not chat_origin or not any(key in content_type.lower() for key in _REWRITABLE_TYPES):
        return body
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        # 解不开就别动它：`errors="replace"` 会把不认识的字节写成 U+FFFD，
        # 那等于我们亲手把一个好文件改坏。
        return body
    return rewrite_addresses(text, chat_origin=chat_origin).encode("utf-8")


async def fetch_asset(db: Db, gate: Gate, *, account_id: str, path: str,
                      chat_origin: str = "") -> PageResponse:
    """取一个静态资源，命中缓存就不出网。

    **资源不需要身份**，所以出网时可以不带凭据——少送一份凭据出门，
    就少一个泄漏面。但仍然走闸口，因为出网必须经过那一个门。

    缓存里存的是**上游原样的字节**；换域名在每次下发时做（见
    :func:`_maybe_rewrite_asset`），因为换成的目标域名是按访问域名定的。
    """
    body_path, type_path = _asset_paths(path)
    if body_path.exists():
        content_type = (type_path.read_text() if type_path.exists()
                        else "application/octet-stream")
        return PageResponse(200, _maybe_rewrite_asset(body_path.read_bytes(),
                                                      content_type, chat_origin),
                            _asset_headers(content_type))

    url = config.settings.upstream_base + path
    async with gate.use(account_id, "file", user_id=None) as lease:
        try:
            # `with_credentials=False`：**资源不需要身份**（这是原设计里明写的一条）
            # ——构建产物是同一份发给所有人的，带上这个号的 cookie 只是多送一份
            # 凭据出门，多一个泄漏面，而且 CDN 对带会话 cookie 的请求直接 403。
            response = await client.request(lease, "GET", url, with_credentials=False)
        except client.UpstreamNetworkError as exc:
            await lease.release(client.network_outcome(exc))
            raise
        await lease.release(response.outcome())

    if response.status != 200 or response.body is None:
        return PageResponse(404, b"", {})

    content_type = response.headers.get("content-type", "application/octet-stream")
    body_path.parent.mkdir(parents=True, exist_ok=True)
    # 先写临时文件再改名：并发读到写了一半的文件会得到一段坏字节。
    tmp = body_path.with_suffix(".part")
    tmp.write_bytes(response.body)
    tmp.replace(body_path)
    type_path.write_text(content_type)

    return PageResponse(200, _maybe_rewrite_asset(response.body, content_type, chat_origin),
                        _asset_headers(content_type))


# ---------------------------------------------------------------- 接口

@dataclass
class ApiResponse:
    status: int
    body: bytes
    headers: dict[str, str]
    stream: AsyncIterator[bytes] | None = None


async def forward_api(db: Db, gate: Gate, *, account_id: str, owner_id: str,
                      path: str, method: str, headers: Mapping[str, str],
                      body: bytes, exclusive: bool, kind: Kind = "history",
                      stream: bool = False, sid: str = "") -> ApiResponse:
    """转发一个接口调用。

    放行名单先判；判完按规则决定「转发 / 本地应答 / 说明后拒绝」。**没有默认转发。**
    """
    action, rule = decide_api(path, exclusive=exclusive)

    if action == "deny":
        return _json_response(404, "not_found")
    if action == "blocked":
        return _json_response(403, "此功能不包含在服务中")
    if action == "block_shared":
        return _json_response(403, "拼车账号不开放这个功能")

    normalized = path.strip("/").replace("backend-alt/", "backend-api/", 1)
    # 会话应答在**独享档要转发上游**：独享本来就不遮身份（方案 3.3），而页面启动数据里
    # 拿到的就是持有者的真实身份——本地合成一个假的会与它对不上，前端据此判「账号过期」，
    # 整页渲染成匿名态。转发不会送出令牌：投影无条件清空凭据字段（`_CREDENTIAL_KEYS`）。
    if action == "local" and normalized == "api/auth/session" and exclusive:
        action = "forward"
    if normalized == SENTINEL_PATH:
        # **「服务端算 sentinel」的落地处。** 官方前端在发消息前会来要一个令牌，
        # 而它自己调不了上游那个接口——那需要 access token，我们刻意不下发给浏览器
        # （它是账号的登录凭据）。以前这个前缀在名单里写着 `local`，但没有任何东西
        # 实现它，于是本地应答抛 `NotFound` → **404**：前端拿不到令牌，一条消息都发不出去。
        # 用户看到的是「页面在、发消息毫无反应」。
        return await _sentinel_for_browser(gate, account_id=account_id, owner_id=owner_id,
                                           kind=kind)

    if action == "local":
        # **统一成 ApiResponse 返回。** 以前这里直接把 `LocalResponse` 交出去，
        # 而调用方（`routes_chat._serve_api`）按 `ApiResponse` 读 `result.stream`——
        # 于是**每一个本地应答的接口都 500**。表现是侧栏「无法加载历史」这种
        # 「页面在、功能不在」的样子，而单测直接调 `forward_api` 看不出问题
        # （那里读的是 `.status`/`.body`，两种形状都有）。
        from chatshare.mirror import local_api
        local = await local_api.answer(
            db, normalized, owner_id=owner_id, method=method, body=body, headers=headers,
            identity=identity.synthetic_identity(owner_id, account_id))
        return ApiResponse(local.status, local.body, local.headers)

    if action == "files":
        # 取文件内容**必须先校验归属**。上游的下载地址只认账号、不认人：
        # 同一个号上用户 A 的文件，B 拿到编号就能取。不校验的话，
        # `files.py` 那套归属台账就只是一份没人看的记录。
        #
        # 校验不过一律 404（不是 403）——「这个文件存在但不给你」本身
        # 就是一条信息：它等于告诉试探的人「这个编号是真的」。
        file_id = file_id_of(normalized)
        if file_id is not None:
            from chatshare.mirror import files
            try:
                await files.assert_owned(db, owner_id, file_id)
            except NotFound:
                return _json_response(404, "not_found")

    url = config.settings.upstream_base + "/" + normalized
    payload = _parse_json(body)

    async with gate.use(account_id, kind, user_id=owner_id) as lease:
        try:
            response = await client.request(
                lease, method, url,
                headers=_headers_for(headers),
                json_body=payload, stream=stream)
        except client.UpstreamNetworkError as exc:
            await lease.release(client.network_outcome(exc))
            raise

        if stream:
            # 流式响应在头部到达时正文还没来，读完第一段前缀才能定性质。
            prefix = await _peek(response.stream)
            await lease.release(_account_evidence(response.outcome(prefix), normalized))
            return ApiResponse(
                response.status, b"", _downstream_headers(response.headers),
                _scrub_stream(_prepend(prefix, response.stream),
                              owner_id, account_id, exclusive))

        outcome = _account_evidence(response.outcome(), normalized)
        await lease.release(outcome)

    if outcome.verdict == "challenge":
        # 同页面那条：挑战页（`cf-mitigated: challenge`）不许当作接口应答下发。
        # 状态码可能是 200，所以按状态码判是挡不住的——前端拿到一张 HTML 挑战页
        # 会当成接口返回解析，然后把它渲染成「未登录」。
        return _json_response(503, "请稍后重试")

    _observe(normalized, account_id, response.body or b"")
    payload_out = _project(response.body or b"", normalized, owner_id,
                           account_id, exclusive)
    if method == "POST" and normalized == "backend-api/files":
        payload_out = await _hide_upload_url(payload_out, db, owner_id, account_id,
                                             exclusive)
    # 有些响应里宣告着一个 socket 地址，官方前端会直连它——而用户连不上上游。
    # 把它改写成指向我们的不透明引用（真地址只在服务端）。**要带上 sid**：
    # 引用必须绑调用方自己的登录态，否则「下线这台设备」下线不了任何东西。
    payload_out = await sockets.rewrite_websocket_urls(
        payload_out, path=normalized, sid=sid, owner_id=owner_id,
        account_id=account_id, origin=_chat_origin(exclusive), db=db)
    return ApiResponse(response.status, payload_out,
                       _downstream_headers(response.headers))


async def _hide_upload_url(payload: bytes, db: Db, owner_id: str, account_id: str,
                           exclusive: bool) -> bytes:
    """把上游返回的**可写**地址换成一个不透明句柄。

    上游这个接口返回的 `upload_url` 是带签名的可写地址：**拿到它就能往这个账号里
    塞东西**。而且它通常在另一个域（`*.oaiusercontent.com` 之类），
    而用户连不上那个域——所以不换掉的话，上传不是「不安全」，是**根本传不上去**，
    页面只会卡在那里转圈。

    换成句柄之后：地址指向我们、归这个用户所有、真地址只在服务端。
    """
    if not payload:
        return payload
    try:
        parsed = json.loads(payload)
    except ValueError:
        return payload
    if not isinstance(parsed, dict):
        return payload
    upstream_url = parsed.get("upload_url")
    if not isinstance(upstream_url, str) or not upstream_url:
        return payload

    from chatshare.mirror import files
    origin = _chat_origin(exclusive)
    if not origin:
        # 聊天域没配就没法给句柄地址。**不退回「把真地址发出去」**——
        # 那正好是这一层要防的事。如实失败，让人看见。
        raise Denied("聊天域未配置，无法提供上传地址")

    ticket = await files.open_upload(db, owner_id, account_id,
                                     name=str(parsed.get("file_name") or ""))
    await files.attach_upstream(db, ticket.handle, owner_id,
                                upstream_id=str(parsed.get("file_id") or ""),
                                upload_url=upstream_url)
    parsed["upload_url"] = f"{origin}/upload/{ticket.handle}"
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode()


def _observe(path: str, account_id: str, body: bytes) -> None:
    """顺手记下需要「看一眼但不需要转发」的东西。

    目前只有研究额度：`conversation/init` 的响应里带着额度桶，而界面要显示
    「本席位还剩几次」（PRD 第 64 题）。**在这里记而不是另发一个请求**——
    旧系统为了拿这个读数反复打上游，那正是 728 次 429 撞在一个号上的原因之一。

    记的是**上游原始读数**，不是投影后的：投影要用到读数，先投影后记就成了循环。
    """
    if path != "backend-api/conversation/init":
        return
    from chatshare.mirror import research
    payload = _parse_json(body)
    if payload is not None:
        research.observe(account_id, payload)


def _json_response(status: int, message: str) -> ApiResponse:
    return ApiResponse(status,
                       json.dumps({"error": message}, ensure_ascii=False).encode(),
                       {"content-type": "application/json; charset=utf-8"})


def _downstream_headers(upstream_headers: Mapping[str, str]) -> dict[str, str]:
    """下发头。

    **逐个列出允许下发的头**，不是删掉几个下发其余——响应头里
    `set-cookie`、`x-...-token` 这类东西漏一个就是一条凭据。
    """
    keep = ("content-type", "cache-control", "etag", "last-modified")
    out = {k: v for k, v in upstream_headers.items() if k in keep}
    # content-length 一律不转发：正文被投影过，长度已经不是原来那个了。
    # 让 ASGI 自己算，比带着一个错的长度更安全。
    return out


async def _peek(stream: AsyncIterator[bytes] | None) -> bytes:
    """取第一段，但不吞掉它后面的内容。"""
    if stream is None:
        return b""
    try:
        return await stream.__anext__()
    except StopAsyncIteration:
        return b""


async def _prepend(first: bytes, rest: AsyncIterator[bytes] | None) -> AsyncIterator[bytes]:
    if first:
        yield first
    if rest is not None:
        async for chunk in rest:
            yield chunk


async def _scrub_stream(stream: AsyncIterator[bytes] | None, owner_id: str,
                        account_id: str, exclusive: bool) -> AsyncIterator[bytes]:
    """流式清洗。

    **按事件边界处理，不按分块边界。** SSE 的一个事件会被 TCP 拆成任意小段，
    逐段做字符串替换会把跨段的模式漏掉。所以这里攒够一个完整事件再处理。

    旧系统在这一点上是漏的：它把生成回复的数据流整个当「干净代理」放过去了，
    没有对里面的身份字段做投影。
    """
    if stream is None:
        return
    buffer = b""
    async for chunk in stream:
        buffer += chunk
        # SSE 事件以空行分隔；最后一个空行之后是不完整的事件，留着等下一段。
        while b"\n\n" in buffer:
            event, buffer = buffer.split(b"\n\n", 1)
            yield _scrub_event(event, owner_id, account_id, exclusive) + b"\n\n"
    if buffer:
        yield _scrub_event(buffer, owner_id, account_id, exclusive)


def _scrub_event(event: bytes, owner_id: str, account_id: str, exclusive: bool) -> bytes:
    """投影一个完整事件。不是 JSON 的行（`event:`、`data: [DONE]`）原样放过。"""
    text = event.decode("utf-8", errors="replace")
    payload = text
    prefix = ""
    for line in text.splitlines():
        if line.startswith("data:"):
            prefix = "data:"
            payload = line[5:].strip()
            break
    try:
        parsed = json.loads(payload)
    except ValueError:
        return event

    mode = "tokens_only" if exclusive else "scrub"
    cleaned = identity.scrub_value(parsed, mode=mode,
                                   identity=identity.synthetic_identity(owner_id, account_id))
    rendered = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    if prefix:
        return (prefix + " " + rendered).encode("utf-8")
    return rendered.encode("utf-8")


def _parse_json(body: bytes) -> dict | list | None:
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def _project(body: bytes, path: str, owner_id: str, account_id: str,
             exclusive: bool) -> bytes:
    """投影一个完整响应体。

    **非 JSON 的响应原样返回**——HTML、二进制、纯文本。这些路径的内容不由
    身份字段构成，而且上一层的页面清洗已经覆盖了 HTML。这里不猜形状。
    """
    if not body:
        return body
    try:
        parsed = json.loads(body)
    except ValueError:
        return body
    mode = "tokens_only" if exclusive else "scrub"
    cleaned = identity.project(parsed, path, mode=mode,
                               identity=identity.synthetic_identity(owner_id, account_id))
    text = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    # JSON 正文里也可能带官方域名（跳转地址、回调地址）。不做的话浏览器会去直连官方。
    return rewrite_addresses(text, chat_origin=_chat_origin(exclusive)).encode("utf-8")
