import asyncio
import anyio
from utils import configs
from utils.request_timing import timed
import hashlib
import json
import os
import random
import sqlite3
import re
import time
from datetime import datetime, timezone

from fastapi import Request, HTTPException
from fastapi.responses import StreamingResponse, Response

import utils.globals as globals
from chatgpt.authorization import verify_token, get_req_token, reject_development_alias
from chatgpt.fp import extract_header_fp, get_fp
from utils.Client import Client
from utils.Logger import logger
from utils.configs import pick_chatgpt_base_url, UpstreamNotConfigured, sentinel_proxy_url_list, force_no_history, file_host, voice_host, accept_language
from gateway.frontend_sync import get_session_cookie, refresh_cached_frontend, current_frontend_request, FrontendSessionError
from gateway.identity import decode_jwt_payload, is_mirror_email, mirror_email
from gateway.sse_parser import extract_data_json, iter_sse_events_async
from utils.usage import record_usage
from gateway.chat_access import browser_owner, current as chat_context
from utils.tiers import enforce_tier
from gateway.generation import admitted_proxy, admit_generation, generation_lifetime, track_generation_client
from gateway.generation import observe_generation_stream, observe_generation_headers, record_generation_submission
from gateway.work_policy import (conversation_payload, enforce_work_policy, is_generation_path,
                                 enforce_conversation_owner, enforce_work_path)
from gateway import sandbox_cache, history_reads
from utils import resp_cache


def generate_current_time():
    current_time = datetime.now(timezone.utc)
    formatted_time = current_time.isoformat(timespec='microseconds').replace('+00:00', 'Z')
    return formatted_time


def _usage_kind(path: str):
    """Coarse usage category for a proxied path; None for non-usage traffic (assets/session)."""
    p = path.lower()
    if "conversation" in p:
        return "conversation"
    if "images/generations" in p:
        return "image"
    if "audio/speech" in p:
        return "audio"
    return None


def _coarse_path(path: str) -> str:
    """日志用的粗粒度路径：去掉首尾斜杠后的前两段。

    会话 id 一类的标识不进日志（``utils/log_buffer`` 会把日志副本送进管理后台），
    而「是哪个端点出的问题」必须留下 —— 与 ``_warn_unparsable_json`` 同一取舍。
    首斜杠先归一：中间件拿到的 scope 路径带它，路由参数不带，两处必须给出同一个值。
    """
    return "/".join(str(path or "").strip("/").split("/")[:2])


def _anon_seed(value) -> str:
    """不可逆标识摘要：可关联，不可反推。

    与 ``gateway/ws_relay.py`` 的 ``_anon`` 是同一套做法（sha256 前 8 位），不另立
    第二套。seed / 账号 token 都是凭据，原值一律不入日志。
    """
    return hashlib.sha256(str(value).encode()).hexdigest()[:8] if value else "-"


def _is_textual_content(content_type: str) -> bool:
    """响应是否可安全按文本缓存（字体/wasm/octet-stream 等二进制会被 atext 破坏，须排除）。"""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("text/"):
        return True
    return ct in (
        "application/json",
        "application/javascript",
        "application/x-javascript",
        "application/xml",
        "application/ld+json",
        "application/manifest+json",
    )


# 官方前端把 first-party ecosystem widget 的沙箱文档放在 `connector-<connector_id>.<站点域名>`
# 上加载（descriptor 里的 uri 写 `connector_openai_deep_research`，拼主机名时下划线换成连字符；
# 两种写法都收，避免上游哪天改回下划线就整块失效）。实测该主机要的就是通用生态沙箱 ——
# `web-sandbox.oaiusercontent.com` 返回的 287 字节引导页与之逐字节相同，也就是 /sandbox/ 路由
# 早已在用的同一个上游。这里只是把「同一个上游」多挂一个主机名入口。
CONNECTOR_HOST_PREFIXES = ("connector-", "connector_")
ECOSYSTEM_SANDBOX_BASE_URL = "https://web-sandbox.oaiusercontent.com"


def is_connector_host(host: str) -> bool:
    """请求 Host 是否为生态 widget 的 connector 主机（忽略端口与大小写）。"""
    hostname = (host or "").split(":", 1)[0].strip().lower()
    return hostname.startswith(CONNECTOR_HOST_PREFIXES)


def connector_site_host(host: str) -> str:
    """connector 主机对应的**站点**主机：`connector-<id>.<站点>` → `<站点>`（保留端口）。

    官方前端就是用 ``hostname = `${subdomain}.${站点主机}` `` 拼出 connector 主机的
    （``Pt``：`t.hostname=`${e}.${t.hostname}``，而 subdomain 里的非字母数字一律换成
    ``-``，因此永远是单个 DNS 标签），所以站点主机就是去掉第一个标签。

    为什么改写要用站点主机而不是 connector 主机自己：沙箱运行时的握手用
    ``window.parent.postMessage({type:"init",...}, <targetOrigin>)`` 定位父页面，而那个
    targetOrigin 字面量在官方 bundle 里是 ``https://chatgpt.com``，网关会把它替换成镜像
    自己的域名。父页面在站点主机上，写成 connector 主机时浏览器按 targetOrigin 直接把消息
    丢掉（父页面 origin 不匹配）——表现为沙箱引导页正常加载、内容区却永远停在
    descriptor 的 ``height_hint``（实测 24px），官方 widget 一个字节都不渲染。
    """
    netloc = (host or "").strip()
    hostname, sep, port = netloc.partition(":")
    _, _, site = hostname.partition(".")
    if not site:
        return netloc
    return f"{site}{sep}{port}" if sep else site


# ===========================================================================
# connector 主机的缓存策略：**不缓存**，因为字节由我们定、而客户端我们够不着
#
# 这一条换过三次，每次都是被测量推翻的，所以把三次都留着。
#
# 一、上游那份 30 天 max-age 不能继承。connector 主机的 `/assets/*` 在 Cloudflare 上是
#     HIT，`cache-control: public, max-age=2592000` **逐字继承上游**；可这条路由的响应体
#     恰恰依赖网关的改写 —— 握手 targetOrigin 要从 `https://chatgpt.com` 改写成站点
#     域名（见 connector_site_host）。于是「修好改写 → 部署 → 边缘继续分发修复前的字节」
#     必然发生。上游文件名带内容哈希，对**上游字节** immutable 是对的；我们下发的字节是
#     「上游字节 × 网关代码版本」，URL 里没有后者，30 天新鲜期对我们是错的判据。
#
# 二、于是改成「保留缓存 + 新鲜期压到零 + 复用前必须校验」：
#     `public, no-cache, must-revalidate`，配一个对**下发字节**算的强 ETag。理论上
#     每次复用都回源校验，改写了一变 ETag 就变、取新体。
#
# 三、2026-09-14 晚实测：这条策略**不够**，而且失败方式极其隐蔽。Cloudflare 的
#     Browser Cache TTL 把我们的 `no-cache` 改写成了
#     `public, max-age=14400, must-revalidate` —— max-age 一旦存在，浏览器就**四小时内
#     根本不来校验**，「复用前必须校验」整条落空。同一个 URL 下于是同时存在两份字节：
#
#       浏览器缓存里的那份  87,226 字节，Bs() → `https://connector-<id>.<站点>`（改写过错的旧版）
#       我们当时在下发的    87,195 字节，Bs() → `https://chatshare.tv`（当前正确版本）
#
#     差 31 字节，正好是两个字符串的长度差。跑的是旧那份：沙箱按 `Bs()` 给
#     `{type:"init"}` 的 targetOrigin 填了 connector 主机，而父页面在站点主机上 ——
#     HTML 规范要求浏览器**静默丢弃**（不抛错、不派发事件、不传端口），于是沙箱那句
#     `await` 永不 settle，widget 一个字节不渲染、iframe 停在 24px，全程无日志。
#     实测绕过缓存重载后同一会话立刻正常：iframe 24px → 374px，沙箱内出现挂载的嵌套 frame。
#
# 结论：**被钉住的副本我们从这一侧无法修复** —— 够不着别人的浏览器缓存，而那份旧
# bootstrap 页又会一直引用旧 bundle，链条自己闭合。既然如此，可缓存性的收益（省
# 一次几百 KB 的传输）就不值得拿「产品在一部分用户那里静默不可用、且我们无从修复」
# 去换。所以现在一律 `no-store`。
#
# ETag 与 304 分支保留：它仍是正确的校验器，而且是**存量受害者唯一的自愈通道** ——
# 手里有旧副本的客户端来校验时，旧 ETag 对不上，就会拿到当前字节。
#
# 代价与升级路径：每次挂载 widget 重取引导页 + JS/CSS + 若干 chunk（约 300KB），全部由
# 我们自己的内存/磁盘缓存（utils/resp_cache、gateway/sandbox_cache）供给，不出网。将来
# 若带宽真的成了问题，正确的方向是**把版本放进 URL**（在引导页里把 `/assets/x.js` 写成
# `/assets/x.js?v=<改写版本>`），而不是把新鲜期放长 —— 版本进 URL 才能让「变更即失效」
# 与「可缓存」同时成立。
# ===========================================================================
CONNECTOR_CACHE_CONTROL = "no-store"

# 上游响应里这些头一旦被继承，就会与我们自己那条缓存策略打架（或把陈旧副本重新授权给
# 中间缓存）。connector 主机上它们一律不转发。
_INHERITED_CACHE_HEADERS = frozenset({
    "cache-control", "expires", "pragma", "etag", "last-modified", "age",
})


def connector_content_etag(content) -> str:
    """connector 主机**下发字节**的强 ETag，形态见 RFC 9110 §8.8.3（双引号包裹）。

    `content` 可能是 str 也可能是 bytes：文本支的改写管线在 str 上跑（`r.atext()` 起，
    `_rewrite_and_scrub` 全程 str），二进制支是 bytes。str 按 Starlette 落盘的 utf-8
    编码算哈希 —— ETag 必须描述**对端收到的那串字节**，不是我们内部表示的形态。
    """
    if isinstance(content, str):
        content = content.encode("utf-8")
    return '"' + hashlib.sha256(content).hexdigest() + '"'


def if_none_match_satisfied(if_none_match: str, etag: str) -> bool:
    """请求的 `If-None-Match` 是否已命中 `etag`。

    用弱比较（RFC 9110 §13.1.2）：两侧的 `W/` 前缀都剥掉再比。Cloudflare 在重新压缩
    或改写实体时会把强 ETag 降级成弱 ETag，弱比较才不会因此漏判成「变了」。
    """
    header = (if_none_match or "").strip()
    if not header:
        return False
    if header == "*":
        return True
    wanted = etag[2:] if etag.startswith("W/") else etag
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == wanted:
            return True
    return False


def connector_cache_headers(content, content_type: str) -> dict:
    """connector 主机响应的缓存头：由我们决定，不继承上游。见 CONNECTOR_CACHE_CONTROL。"""
    return {
        "cache-control": CONNECTOR_CACHE_CONTROL,
        "etag": connector_content_etag(content),
        "content-type": content_type,
    }


def connector_cache_response(content, *, content_type, status_code, request,
                             extra_headers=None, background=None, source=None):
    """connector 主机响应的统一出口：缓存头归我们，`If-None-Match` 命中就回 304。

    `If-None-Match` 只在对端手里已经有副本时才会带上（首次拉取没有），所以没有该头的
    请求照旧走 200 + 完整体；304 分支只可能出现在「对端缓存了一份、要问我们还有没有变」
    的那一刻 —— 也就是部署之后必须被问的那一次。

    `source` 只用于把「这份字节是留档来的还是现取的」写进响应头，方便在浏览器侧一眼看出
    走了哪条路。留档本身在 `connector_asset_response` / `connector_last_known_good` 里
    （见 gateway/sandbox_cache.py）：上游那个沙箱是我们一方 widget 的**运行时依赖**，
    它坏一分钟不该等于我们白屏一分钟。
    """
    headers = dict(extra_headers or {})
    headers.update(connector_cache_headers(content, content_type))
    if source:
        headers["x-sandbox-cache"] = source
    if if_none_match_satisfied(request.headers.get("if-none-match", ""), headers["etag"]):
        return Response(status_code=304, headers=headers, background=background)
    return Response(content=content, headers=headers, status_code=status_code, background=background)


def connector_last_known_good(base_url, path, *, request, rewrite=None, reason="", background=None):
    """回放上一次成功下发的字节；没有副本返回 None。

    `rewrite` 是**当前请求**的改写闭包：留档存的是上游原文，回放时用这一次的站点域名重新
    改写，所以两条沙箱路由（connector 主机与 `/sandbox/`）能共用同一份原文而不互相串字节，
    预热也不必知道任何域名。
    """
    replay = sandbox_cache.load(base_url, path)
    if replay is None:
        return None
    content, content_type = replay["content"], replay["content_type"]
    if rewrite is not None and isinstance(content, str):
        content = rewrite(content, content_type)
    logger.warning(f"[sandbox_cache] phase=replayed base={base_url} path={path!r} "
                   f"{reason} bytes={len(content)}")
    return connector_cache_response(content, content_type=content_type, status_code=200,
                                    request=request, background=background, source="replayed")


def connector_error_response(raw, *, content_type, status_code, request, background=None):
    """上游的错误不是我们的内容：不留 ETag、不许任何中间缓存存下来。

    否则上游修好之后，我们自己的边缘还会继续分发这份错误应答 —— 2026-09-14 实测就是
    如此：同一个 404 带着我们的 ETag、`cf-cache-status: HIT`。
    """
    headers = {
        "cache-control": "no-store",
        "content-type": content_type,
        "x-sandbox-cache": "miss",
    }
    return Response(content=raw, headers=headers, status_code=status_code, background=background)


def connector_asset_response(raw, *, base_url, path, content_type, status_code, request,
                             rewrite=None, extra_headers=None, background=None):
    """connector 主机资源的唯一出口：留档 / 改写 / 回放 / 出缓存头，四件事都在这里定。

    喂进来的是**上游原文**（str 或 bytes，不是 None），不是我们下发的字节 —— 留档存的、
    改写的、以及命中时回放的都是它，所以「存了什么」和「发了什么」不可能漂移。

    `rewrite` 为 None 表示这一支不做改写（二进制路径），回放时也就照原样回放。
    """
    if status_code >= 300:
        replayed = connector_last_known_good(
            base_url, path, request=request, rewrite=rewrite,
            reason=f"upstream_status={status_code}", background=background)
        if replayed is not None:
            return replayed
        logger.warning(f"[sandbox_cache] phase=miss base={base_url} path={path!r} "
                       f"upstream_status={status_code} no_last_known_good")
        return connector_error_response(raw, content_type=content_type, status_code=status_code,
                                       request=request, background=background)
    stored = sandbox_cache.store(base_url, path, raw, content_type)
    content = rewrite(raw, content_type) if (rewrite is not None and isinstance(raw, str)) else raw
    return connector_cache_response(content, content_type=content_type, status_code=status_code,
                                    request=request, extra_headers=extra_headers,
                                    background=background, source="stored" if stored else "unchanged")


def host_from_asgi_scope(scope) -> str:
    for key, value in scope.get("headers", ()) or ():
        if key == b"host":
            return value.decode("latin-1")
    return ""


class ConnectorHostSandboxMiddleware:
    """把 connector 主机的请求交给沙箱反代，且必须发生在**路由之前**。

    为什么是中间件而不是路由里的一支：widget 引导页请求的是该主机的 `/`，而 `/`
    已经被站点 landing 路由占了 —— 它会把匿名访客 302 到 /dashboard。FastAPI 按注册
    顺序取首个匹配，兜底路由注册在最后，所以在兜底里加分支永远轮不到 `/`。
    （实测：302 → location: /dashboard。）

    为什么不用 BaseHTTPMiddleware：它会给**每一个**请求套一层 send 包装，
    而这个网关的核心是 SSE 流式对话（长连接、逐块 flush）。这里只需要一个
    Host 判断，其余请求原样 pass-through，用纯 ASGI 中间件零成本。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not is_connector_host(host_from_asgi_scope(scope)):
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        try:
            response = await chatgpt_reverse_proxy(request, (scope.get("path") or "/").lstrip("/"))
        except HTTPException as exc:
            # 中间件没有 FastAPI 的异常处理器，HTTPException 会直接变成 500。
            # 换成裸响应之后这条路径再也没有第二个人记录：对端拿到一个状态码与一行
            # 纯文本，而我们这边**一行都没有** —— 现象是 widget 静默不渲染、日志干净。
            # 今天能到这里的 HTTPException 都先在本模块内记过（502/500 那两处），
            # 这一行记的是**对端实际收到的那个状态码**，也是将来新增 raise 点的兜底。
            # ``detail`` 取自本模块与本函数的本地词表（固定文案），仍按有界字段落。
            logger.warning(f"[connector_host] phase=error status={exc.status_code} "
                           f"path={_coarse_path(scope.get('path'))} "
                           f"detail={str(exc.detail)[:120]!r}")
            response = Response(status_code=exc.status_code, content=str(exc.detail))
        await response(scope, receive, send)


# ===========================================================================
# 响应身份脱敏：判定必须是可枚举的
#
# 2026-09-14 之前这一块是 fail-open 的，两个方向都能漏：
#
#   1. 前置条件是 `"application/json" in content_type` —— 一个**子串**判据。
#      上游把 content-type 换成 `text/json`、`application/jsonl`、`+json` 之外的
#      任何花样、或者干脆不给 content-type，整条脱敏就被静默跳过；
#   2. 字段表 `_GENERIC_IDENTITY_FIELDS` 是一张 **denylist** —— 上游新增一个身份
#      字段（`contact_email`、`mobile`……）就静默泄漏。
#
# 现在把这两处都换成有判据的判定：
#
#   * 范围由 seed cookie 与 path 决定 —— `identity_scrub_scope`，3 个取值的纯函数；
#   * 「是不是 JSON」由**响应体本身**决定（`_json_container`）—— 解析得出 dict/list
#     才算 JSON，不看 header。于是「体不是 JSON」是可复现、可断言的（不是「header
#     里没那个子串」这种无法验证的说法）；
#   * 能动手的字段由四个**识别器**决定（`_scrub_identity_fields` /
#     `_scrub_identity_values`），四个都是纯函数式的判定：
#       R1 字段名表：身份节点内全量生效 + `account_*` 前缀（任意层级）；
#       R2 身份键名词根：**身份节点内**，键名带 `name` / `phone` / `address` 一类的
#          词根就动手 —— 上游新增 `real_name` / `display_name` / `address` 时字段名表
#          追不上，词根追得上；
#       R3 邮箱族：键名精确命中，或键名暗示是邮箱且值就是邮箱形状 —— 在账号面的
#          **任意层级**都生效（`contact_email`、`login_email` 这类上游新字段名正落在
#          字段名表之外）；
#       R4 电话形状：只在身份节点内生效 —— 纯数字加分隔符的形状会撞上日期串，在身份
#          节点之外按形状判定的误伤面（会话正文、附件名）大于收益。
#
# **「未脱敏」不是一个布尔量，而是一组具名理由**：一条响应原样下发时，放它过去的那段
# 判定产出标签（`UNSCRUBBED_*` 常量），`UNSCRUBBED_CASES` 只是给这些标签配的
# 文字说明。上一版把顺序反过来 —— 表是手写的、实现从不读它，测试拿表和另一张手写的
# 表比集合。两张手写表相等不代表实现对得上：把 `_scrub_identity_fields` /
# `_scrub_identity_values` / `_scrub_json_container` 全换成返回 0 的 no-op
# （= 凭空新增一整类逃逸），那条测试仍然全绿。实测 2026-09-14。
#
# 现在的链条是：**做判定的代码产出标签** → `ScrubReport` 收集 → 测试驱动真实载荷比对
# 登记表（tests/test_identity_scrub_policy.py 第 10 节）。测试能证明的是：
#
#   * 每条语料载荷的判决与声明一致（识别器一停摆就红）；
#   * 实现声明的标签集合（模块里的 `UNSCRUBBED_*` 常量）与登记表逐项相等。
#
# 测试**不能**证明的是：一条绕过判定、既不产出任何标签、也不在语料里的新分支。
# 可枚举的是「实现认得的理由」，不是「所有可能的分支」。
#
# 上一版把「替换计数为 0」直接读成「体里没有身份字段」，这两件事并不等价 —— 计数为 0
# 还包含「R1–R4 都认不出」的那一类（身份节点里的 `bio`、非身份节点里的 `address`），
# 实测 2026-09-14 因此漏过 `/me` 的 `real_name` / `display_name` / `address`，以及
# `backend-alt/me` 顶层的 `name` / `phone_number`。计数仍然只驱动「要不要重写 body」，
# 判决另走标签 —— 两件事不再互相冒充。
#
# 遵守一条不变量：**只有真的替换了字段才重写 body**。没命中识别器的响应逐字节
# 原样下发，既不会被重新序列化，也不会因为多一层解析而改变。
# ===========================================================================

# 脱敏范围：该响应体按哪一档处理。
SCRUB_SCOPE_NONE = "none"          # 不脱敏（见 UNSCRUBBED_CASES）
SCRUB_SCOPE_ACCOUNT = "account"    # 只替换 account_* 字段 + 识别出的身份节点 + 邮箱族
SCRUB_SCOPE_IDENTITY = "identity"  # 顶层即身份对象：字段名表与键名词根全量生效 + 值形状判据

# ---------------------------------------------------------------------------
# 判决标签：「一条响应凭什么原样下发」的取值集合，由**做判定的那段代码**产出。
#
# 命名约定是判据的一部分：`UNSCRUBBED_` 前缀的字符串常量就是登记的残留情形，
# UNSCRUBBED_CASE_LABELS 由它们**推导**出来（不是在别处再手写一遍），测试断言
# 「推导出来的集合 == 登记表 == 语料实测产生的集合」。
# ---------------------------------------------------------------------------
SCRUB_ACTED = "scrubbed"           # 不是残留情形：识别器动手了，响应已被重写

UNSCRUBBED_SCOPE_NONE = "scope_none"
UNSCRUBBED_BODY_NOT_A_JSON_CONTAINER = "body_not_a_json_container"
UNSCRUBBED_STREAMED_OR_BINARY_BODY = "streamed_or_binary_body"
UNSCRUBBED_NOTHING_RECOGNIZABLE = "nothing_recognizable"
UNSCRUBBED_IDENTITY_FIELD_OUTSIDE_IDENTITY_NODES = "identity_field_outside_identity_nodes"
UNSCRUBBED_IDENTITY_FIELD_WITH_AN_UNRECOGNIZED_KEY = "identity_field_with_an_unrecognized_key"
UNSCRUBBED_UNREGISTERED_PATH_FAMILY = "unregistered_path_family"
UNSCRUBBED_OPAQUE_IDENTIFIER_KEY = "opaque_identifier_key"
UNSCRUBBED_PHONE_SHAPED_VALUE_OUTSIDE_IDENTITY_NODES = \
    "phone_shaped_value_outside_identity_nodes"
UNSCRUBBED_IDENTITY_INSIDE_FREE_TEXT = "identity_inside_free_text"

# 模块里声明的全部残留标签，由常量名推导 —— 新加一个 `UNSCRUBBED_*` 常量就自动进这个
# 集合，登记表没跟上时测试立刻红（不需要谁记得去改第二处）。
# 用 locals() 而不是 globals()：本模块顶部 `import utils.globals as globals` 把内置
# 的 globals 遮住了；模块层级的 locals() 就是模块字典。推导放在常量**全部**定义之后。
def _declared_unscrubbed_labels(namespace):
    return frozenset(
        value for name, value in namespace.items()
        if name.startswith("UNSCRUBBED_") and isinstance(value, str)
    )


class ScrubReport:
    """一次响应脱敏的判决记录（**可选的诊断通道**，生产路径不开启）。

    为什么存在：判决必须由做判定的代码产出，而不是从「替换计数」反推。「计数为 0」
    既可能是「体里本就没有身份字段」，也可能是「识别器全都没认出来」——上一版正是
    在这里把两件事混成一件。

    **只在传了实例时才收集**：残留标签的识别要在**非身份节点**上逐值跑形状判据，而
    会话正文的全部字符串都在这条路上，生产路径不付这份开销。所以准确说法是：
    **开启该通道时**判决由实现产出；未开启时实现只输出「改没改 body」这一个布尔量。
    """

    __slots__ = ("labels", "verdict")

    def __init__(self):
        self.labels = set()
        self.verdict = frozenset()

    def note(self, label):
        """在做判定的那一行记一笔「这里决定不动手，理由是 label」。"""
        self.labels.add(label)

    def settle(self, *, replaced):
        """一次响应处理完后定判决：要么动手了，要么有一条具名的理由。

        只在真的没动手时才让残留标签说话 —— 一条被改过的响应不属于任何残留情形，
        它里面的 `bio` 之类的漏点不改变「这条响应被脱敏了」这个事实。
        """
        if replaced:
            self.verdict = frozenset({SCRUB_ACTED})
        elif self.labels:
            self.verdict = frozenset(self.labels)
        else:
            self.verdict = frozenset({UNSCRUBBED_NOTHING_RECOGNIZABLE})
        return self.verdict


# 账号面路径前缀：这些路径的响应体属于账号持有者，可能带身份字段。
# backend-alt 是同一批上游端点的镜像别名（见 gateway/backend.py 中成对注册的路由），
# 此前只判 "backend-api/" 子串，backend-alt/* 整族漏判。
_ACCOUNT_SCOPED_PREFIXES = ("backend-api/", "backend-alt/")

# 顶层就是身份对象的路径叶子段：字段名表与键名词根在这一层全量生效（identity=True）。
# 按「账号面前缀 × 叶子段」展开而不是写死 `backend-api/*` —— 镜像别名是**同一个上游
# 端点**的另一条路径，只认主名会让 `backend-alt/me` 掉进 account 档，顶层的
# `name` / `phone_number` 便无人替换（实测 2026-09-14）。
_IDENTITY_LEAVES = ("me", "settings", "user")
_IDENTITY_PATHS = frozenset(
    prefix + leaf for prefix in _ACCOUNT_SCOPED_PREFIXES for leaf in _IDENTITY_LEAVES
)
# /me 的 `orgs` 在身份节点列表之外，单独一支处理（工作区名 / 描述）。同样按前缀展开。
_ME_PATHS = frozenset(prefix + "me" for prefix in _ACCOUNT_SCOPED_PREFIXES)

# 下钻时视为「身份节点」的字段名：命中的节点，其**直接子字段**按身份字段处理。
# 注意这是**一层**语义（子节点再往下会重新按字段名判定），刻意如此：模型 / 工具 /
# 业务对象里的 name 不能动，`{"account": {"business": {"name": ...}}}` 里的 business
# 名也不是身份字段。
_IDENTITY_NODE_KEYS = frozenset({"user", "profile", "account", "owner"})

# 值形状判据适用的**例外键**：这些键的值本来就可能是纯数字串（标识、时间戳），
# 长得像电话也不能置空。id 一类的标识必须原样保留，否则前端拿不到稳定的键。
_IDENTITY_OPAQUE_KEYS = frozenset({
    "id", "account_id", "user_id", "chatgpt_account_id", "chatgpt_user_id",
    "conversation_id", "message_id", "created_at", "created_time", "updated_at", "iat", "exp",
})

# 通用反代里 JSON 载荷中会暴露账号持有者真实身份的字段 → 匿名化值。
# 这是**已知字段名**那一层（R1），只用于**不可按值识别**的字段（姓名、头像、电话）。
# email 族不在这张表里：它有值形状判据，走 _scrub_identity_values（见那里的注释）。
_GENERIC_IDENTITY_FIELDS = {
    "account_name": "ChatGPT",
    "name": "ChatGPT",
    "first_name": "ChatGPT",
    "last_name": "",
    "phone_number": "",
    "picture": "",
}

# R2：字段名表之外的第二层**键名**判据 —— 键名里出现这些词根就按身份字段处理。
#
# 为什么需要：字段名表是精确匹配的 denylist，上游新增 `real_name` / `display_name` /
# `address` 这类字段时它追不上。实测 2026-09-14：`/me` 的
# `{"user": {"real_name": …}}`、`{"display_name": …, "address": …}` 与
# `backend-alt/me` 顶层的 `name` / `phone_number` 都曾是逐字节原样返回。
#
# 为什么只在身份节点生效（identity=True）：在模型 / 工具 / 业务对象 / 会话节点里，
# `name` 是**业务名**（`backend-api/models` 的 `{"name": "GPT-5"}`），`address` 一类的
# 词根同样会撞上业务字段，这一层的误伤面（把用户可见的业务数据改坏）大于收益。
# 非身份节点的残留是**枚举过的**：见 UNSCRUBBED_CASES 的
# `identity_field_outside_identity_nodes` 与 `phone_shaped_value_outside_identity_nodes`。
#
# 值只有两种落法（见 _identity_token_value）：字符串用词根对应的合成值，数字置 0。
# 容器与布尔值不动手 —— 把 dict/list 换成字符串会改坏结构，而布尔值不承载身份文本。
_IDENTITY_KEY_TOKENS = {
    # 命名类：合成值而不是空串，与 R1 的 `name` 保持同一套取值（见 _GENERIC_IDENTITY_FIELDS）
    "name": "ChatGPT",        # real_name / display_name / full_name / nickname / username / given_name
    "surname": "ChatGPT",     # surname 不含 "name"，单列
    "forename": "ChatGPT",
    # 联系方式 / 住址 / 证件：清空
    "phone": "",
    "mobile": "",
    "telephone": "",
    "fax": "",
    "address": "",
    "street": "",
    "postcode": "",
    "zip": "",
    "birth": "",              # birthday / birth_date / date_of_birth
    "ssn": "",
    "passport": "",
    "national_id": "",
    "tax_id": "",
    # 头像 / 其它个人属性
    "avatar": "",
    "picture": "",
    "gender": "",
    "nationality": "",
}

# `UNSCRUBBED_CASE_LABELS` 里每个标签的**文字说明**（不是标签的来源）。
#
# 标签的来源是实现：做判定的代码在决定不动手时 `report.note(<标签常量>)`，
# tests/test_identity_scrub_policy.py 第 10 节驱动真实载荷收集实际产生的标签，断言
# 三件事相等 —— 语料实测集合 == 本表键集合 == UNSCRUBBED_CASE_LABELS。
#
# 每一项都是**设计取舍**（后续若上游给出结构信息，多数都可以闭合），不是被证明
# 「不可闭合」。写成「不可」是过强声明：本项只主张「当前未闭合，理由是 X」。
UNSCRUBBED_CASES = {
    UNSCRUBBED_SCOPE_NONE:
        "无 seed cookie（直连 API 客户端 / 匿名）。这类响应里没有镜像用户需要看到的"
        "账号持有者身份 —— 判定见 identity_scrub_decision。",
    UNSCRUBBED_BODY_NOT_A_JSON_CONTAINER:
        "响应体解析不出 dict/list（非 JSON 文本、标量 JSON、空体）。"
        "判定看体本身，不看 content-type；header 声称 JSON 却给不出容器时额外告警。"
        "SSE 帧不在此列：content-type 含 stream 的响应在路由分流处就走不到解析器。",
    UNSCRUBBED_STREAMED_OR_BINARY_BODY:
        "流式（content-type 含 stream）与图片 / 音频 / 视频分支：body 是协议帧或二进制，"
        "原样转发、从不进解析器 —— 分流判据 passthrough_branch 同时给出这一格的标签。",
    UNSCRUBBED_NOTHING_RECOGNIZABLE:
        "是 JSON 容器、scope 也生效，但没有任何字段命中 R1–R4，体里本就没有身份字段；"
        "响应逐字节原样下发（这条是**空操作**，不是漏）。",
    UNSCRUBBED_IDENTITY_FIELD_OUTSIDE_IDENTITY_NODES:
        "身份字段出现在身份节点之外：除邮箱族（R3）与 `account_*` 前缀（R1）外，所有"
        "识别器在这一层刻意不生效 —— 同样一个 `{\"name\": …}` 在模型 / 工具 / 业务对象 / "
        "会话节点里是业务名（`backend-api/models` 的 `{\"name\": \"GPT-5\"}`），"
        "按名字替换会改坏用户可见的业务数据。身份对象挂在未登记的键名下"
        "（`{\"personal\": {\"name\": …}}`、`{\"shipping_address\": {\"street\": …}}`）"
        "也落在这一格。**当前未闭合**：要闭合就得先能区分「业务名」与「持有者姓名」，"
        "上游没有给出这个结构信息。",
    UNSCRUBBED_IDENTITY_FIELD_WITH_AN_UNRECOGNIZED_KEY:
        "身份节点内、**键名认不出**的字段：键名不含任何词根、也不暗示邮箱，值也不是"
        "字符串形状的邮箱 / 电话（`bio`、`note`、`{\"email_pref\": \"John Smith\"}`、"
        "`{\"contact\": 13800138000}`）。**当前未闭合**：词根表追不上任意命名，按值形状"
        "判定又会改坏正文（见 identity_inside_free_text）。命中词根的键不受此限 —— "
        "数字形式的电话照样置 0。",
    UNSCRUBBED_UNREGISTERED_PATH_FAMILY:
        "路径族必须显式登记（`_ACCOUNT_SCOPED_PREFIXES` × `_IDENTITY_LEAVES`）：上游若再"
        "出现一个镜像别名前缀（`backend-alt` 就是这么来的），未登记就整族判成 none。"
        "闭合方式是把前缀加进登记表（加完整族自动同档）。已知的等价写法（大小写、"
        "多斜杠、`.`/`..` 段、首尾斜杠）已由 _normalized_path 归一到同一档，不再是缺口。",
    UNSCRUBBED_OPAQUE_IDENTIFIER_KEY:
        "`_IDENTITY_OPAQUE_KEYS` 里的标识字段对所有识别器豁免（含邮箱形状）："
        "这些值要原样回传给上游（frontend 拿它做查找键），换掉会让上游认不出，"
        "代价是把一次可用的请求变成 404。这一格只在豁免**真的挡下了一次替换**时记 —— "
        "`{\"id\": \"u-1\"}` 这类普通标识不会被记成残留，否则标签没有分辨力。",
    UNSCRUBBED_PHONE_SHAPED_VALUE_OUTSIDE_IDENTITY_NODES:
        "身份节点之外、电话形状的值（`{\"contact_phone\": \"13800138000\"}`）："
        "纯数字加分隔符的形状与日期串（`2026-09-14`）靠形状分不开，"
        "在正文与附件名上误伤的代价大于收益。",
    UNSCRUBBED_IDENTITY_INSIDE_FREE_TEXT:
        "身份信息夹在一段更长的文本里（`\"John Smith, 1 Main St\"`、正文里提到邮箱）："
        "形状判据锚定整串（见 _EMAILISH 的注释），改它就是改用户数据。"
        "**当前未闭合**：要闭合需要能判定「这段正文里的这个子串是身份」，"
        "靠形状做不到（见 test_conversation_content_is_not_rewritten_by_the_email_rule）。",
}

# 全部 `UNSCRUBBED_*` 常量都已经定义好了，现在推导一次（顺序：必须在常量之后）。
UNSCRUBBED_CASE_LABELS = _declared_unscrubbed_labels(locals())

# email 族：必须是**合成值**而不是空串 —— 官方前端有一条不变量，user 必须至少有
# email 或 phone，两者都空会让它抛错并带走依赖用户状态的整块 UI（实测 2026-09-13：
# 「User should have either email or phone number, but none are present」，组合框
# 左侧的「+」工具菜单与其中的深度研究入口都在那块 UI 里）。合成规则见
# gateway.identity.mirror_email：由账号 id 派生，稳定且不可反推。
# 这两个键名精确命中时，无论值的形状如何都按邮箱处理。
_EMAIL_FIELDS = ("email", "account_email")
# 键名**暗示**这是邮箱的判据（上游新增字段名最常见的就是这类变体：contact_email、
# login_email、backup_email……）。键名暗示 + 值也是邮箱形状才动手 —— 单独看键名会
# 误伤 gmail_thread_id 这类恰好带 "mail" 的标识字段。
_EMAIL_KEY_HINTS = ("email", "mail")

# 值形状判据。锚定整串（不做部分替换）：一个字段要么**就是**邮箱/电话，要么不动。
# 保守是有意的 —— 宁可漏掉「一段正文里夹着的邮箱」，也不要把某个正常值整体改掉。
_EMAILISH = re.compile(r"^[^@\s]{1,64}@[^@\s.]+(\.[^@\s.]+)+$")
# 电话：可选 +、首尾都是数字、中间只允许数字与常见分隔符，且至少 7 位。全字母的
# uuid / 带连字符的 `acc-9` 都不匹配；纯数字串由 _IDENTITY_OPAQUE_KEYS 兜住。
_PHONEISH = re.compile(r"^\+?[0-9][0-9\s().\-]{5,}[0-9]$")
# 纯日期串（2026-09-14）形状上就是「数字 + 分隔符」，与电话无法靠形状区分：
# 显式排除，否则身份节点里的日期字段会被置空。
_DATEISH = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _normalized_path(path: str) -> str:
    """路径归一化：判定看的是**端点的身份**，不是调用方的拼写。

    只服务于脱敏范围的判定（与路由、缓存键、上游 URL 都无关 —— 本函数只被
    ``identity_scrub_scope`` 与 /me 的 orgs 分支用到），因此可以**只管更严**：

    * 去首尾斜杠、折叠重复斜杠、丢掉 `.` 段、按文本解掉 `..` 段、取小写。

    为什么需要：兜底路由是 ``{path:path}``，任何拼写都会原样转发上游，而上游对大小写 /
    多斜杠 / 点段的宽容度未知。判定只看字符串就会给出**更松**的一档 ——
    ``Backend-Api/me`` 曾经判成 none，等于整条响应不脱敏（同一族的 bug 已经在
    ``backend-alt/me`` 上被实测到一次）。归一之后这些等价写法落进同一档；认不出的
    路径族（未登记的前缀）是枚举过的残留，见 UNSCRUBBED_CASES 的
    ``unregistered_path_family``。
    """
    segments = []
    for segment in (path or "").replace("\\", "/").split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            # 文本解析（不碰文件系统）：上游若把 `a/../b` 解成 `b`，这里必须同档，
            # 否则同一份响应会有两种脱敏强度。
            if segments:
                segments.pop()
            continue
        segments.append(segment)
    return "/".join(segments).lower()


def identity_scrub_decision(*, seed_cookie, path):
    """``(scope, 残留标签或 None)`` —— 范围判定与它**凭哪条理由判成 none** 一起给出。

    标签在这条判定的**内部**产出，不在调用方或测试里另写一遍；``identity_scrub_scope``
    只是取第一个元素的薄包装（路由与既有调用点的契约不变）。

    为什么合并成一个函数：上一版的「未脱敏有两种情形」是在别处手写、跟这里的判定
    没有任何机械联系 —— 改一处不会让另一处红。现在「没 seed cookie」与「路径族没登记」
    各自对应一个标签，谁改这里的判定谁就必须面对这两个标签。
    """
    if not seed_cookie:
        return SCRUB_SCOPE_NONE, UNSCRUBBED_SCOPE_NONE
    normalized = _normalized_path(path)
    if not normalized.startswith(_ACCOUNT_SCOPED_PREFIXES):
        return SCRUB_SCOPE_NONE, UNSCRUBBED_UNREGISTERED_PATH_FAMILY
    return (SCRUB_SCOPE_IDENTITY if normalized in _IDENTITY_PATHS else SCRUB_SCOPE_ACCOUNT), None


def identity_scrub_scope(*, seed_cookie, path) -> str:
    """该响应体应采用哪一档脱敏。纯函数 —— 全部判定都能被枚举着测。

    none     —— 无 seed cookie（直连 API 客户端 / 匿名），或路径不在已登记的账号面
                （见 identity_scrub_decision 与 UNSCRUBBED_CASES 的两格）；
    account  —— 账号面路径：只替换 account_* 前缀字段、识别出的身份节点与邮箱族；
    identity —— 顶层即身份对象的路径（/me | /settings | /user，主名与镜像别名同档）：
                字段名表与键名词根全量生效，并加上值形状判据。
    """
    return identity_scrub_decision(seed_cookie=seed_cookie, path=path)[0]


def _media_type(content_type) -> str:
    """content-type 的媒体类型部分（小写、去参数），判定不依赖大小写与参数。"""
    return str(content_type or "").split(";", 1)[0].strip().lower()


def _looks_like_json_media(content_type) -> bool:
    """header 是否声称这是 JSON。只用于告警：判定 JSON 与否看的是响应体。"""
    media = _media_type(content_type)
    return media in ("application/json", "text/json") or media.endswith("+json")


def _parse_json_body(content):
    """解析响应体，返回 ``(是否解析得出 JSON, 容器或 None)``。

    这是「是不是 JSON」的**唯一**判据：由体本身决定，不看 content-type。旧实现用
    `"application/json" in content_type` 做前置条件，上游换个 content-type 就整条
    绕过脱敏 —— 那是一条无法验证的路径，这条不是。

    第二个返回值只认 dict/list：标量 JSON（``null`` / ``123`` / ``"str"``）没有字段
    可脱敏，但它**是**合法 JSON，不算异常；解析失败才算。
    """
    try:
        payload = json.loads(content)
    except (ValueError, TypeError):
        return False, None
    return True, payload if isinstance(payload, (dict, list)) else None


def _identity_token_hit(key_lower: str) -> bool:
    """键名是否命中 R2 的词根表（只看键名，不看值类型）。"""
    return any(token in key_lower for token in _IDENTITY_KEY_TOKENS)


def _key_declined_outside_identity_nodes(key, value) -> bool:
    """非身份节点里，一个**在身份节点内会被替换**的字段 —— ``identity_field_outside_identity_nodes``。

    只在 report 开启时被调用（判据本身要多跑一遍词根扫描，会话正文里每个键都会经过）。
    """
    if isinstance(value, str) and value and _PHONEISH.match(value) and not _DATEISH.match(value):
        # 值形状那一格负责，不在这里重复记账（同一个字段只该落一格）。
        return False
    if key in _GENERIC_IDENTITY_FIELDS and not key.startswith("account_"):
        return True                     # account_* 在非身份层本来就会动手
    if _identity_token_value(key, value) is not None:
        return True                     # R2 在身份节点内会命中
    key_lower = key.lower()
    if (isinstance(value, str) and value and _EMAILISH.match(value)
            and not (key in _EMAIL_FIELDS
                     or any(hint in key_lower for hint in _EMAIL_KEY_HINTS))):
        # R3 的形状半边**只在身份节点外要求键名暗示邮箱**：一个邮箱形状的值挂在
        # 不暗示邮箱的键名下（`{"login": "bob@example.com"}`），身份节点内会被替换，
        # 身份节点外不会。上一版的表把这一层写成「R3 全量生效」，与代码不符。
        return True
    return False


def _unrecognized_identity_key(key, value) -> bool:
    """身份节点内、判定表与词根表都没认出来的字段 —— ``identity_field_with_an_unrecognized_key``。

    只在 report 开启时被调用。
    """
    if key in _IDENTITY_OPAQUE_KEYS or key in _GENERIC_IDENTITY_FIELDS or key in _EMAIL_FIELDS:
        return False
    if _identity_token_hit(key.lower()):
        return False                    # 命中词根的键单列（值类型豁免见 _identity_token_value）
    if isinstance(value, (dict, list)):
        return False                    # 容器交给下钻，不是「认不出的字段」
    if isinstance(value, str) and value and _EMAILISH.match(value):
        return False                    # R3 值形状
    if isinstance(value, str) and value and "@" in value:
        return False                    # 夹着邮箱的正文归 identity_inside_free_text
    if (isinstance(value, str) and value and _PHONEISH.match(value)
            and not _DATEISH.match(value)):
        return False                    # R4（身份节点内）
    return True


def _value_declined_label(*, key, value, identity):
    """值级判据**不动手**时的具名理由（None = 这里没有未脱敏的东西）。

    只在 report 开启时被调用：判据与 ``_scrub_identity_values`` 一一对应，多出来的
    那几步正是**在非身份节点上补跑形状判据** —— 生产路径不付的那份开销。
    """
    if not isinstance(value, str) or not value:
        return None
    if key in _IDENTITY_OPAQUE_KEYS:
        # 豁免只在它**真的挡下了一次替换**时才算残留情形，否则每个 conversation_id
        # 都会报这一格，标签就没有分辨力了。
        if is_mirror_email(value):
            return None
        key_lower = key.lower()
        hints_email = key in _EMAIL_FIELDS or any(h in key_lower for h in _EMAIL_KEY_HINTS)
        would_have_fired = (
            (_EMAILISH.match(value) and (identity or hints_email))
            or (identity and _PHONEISH.match(value) and not _DATEISH.match(value))
            or (identity and _identity_token_hit(key_lower))
        )
        return UNSCRUBBED_OPAQUE_IDENTIFIER_KEY if would_have_fired else None
    if is_mirror_email(value):
        return None
    phoneish = _PHONEISH.match(value) and not _DATEISH.match(value)
    if _EMAILISH.match(value):
        return None                     # R3：邮箱形状命中（键名条件不满足时不替换，见上）
    if identity and phoneish:
        return None                     # R4：身份节点内替换
    if phoneish:
        return UNSCRUBBED_PHONE_SHAPED_VALUE_OUTSIDE_IDENTITY_NODES
    if "@" in value:
        return UNSCRUBBED_IDENTITY_INSIDE_FREE_TEXT
    return None


def _scrub_identity_values(node, *, identity, report=None) -> int:
    """值级脱敏（字段名表之外的那一层），返回替换计数。

    为什么需要这一层：`_GENERIC_IDENTITY_FIELDS` 是字段名 denylist，上游新增一个
    身份字段就静默泄漏。字段名追不上，值的形状追得上。

    * **email 族**：键名精确命中（`email` / `account_email`），或键名暗示是邮箱且值
      就是邮箱形状 —— 一律替换成合成值。**身份节点内不要求键名条件**（值形状单独成立
      即可），身份节点外要求键名精确命中或暗示 —— 上一版的注释把这一层写成「不看
      scope 层级」，与代码不符。
    * **电话形状**：只在身份节点内替换。纯数字加分隔符的形状会撞上日期串，在身份
      节点之外误伤的代价（把某个正常值置空）大于收益。
    * **不重写正文**：形状判据只作用于「值**就是**邮箱/电话」的字段，因此会话正文、
      附件名里恰好出现的邮箱形状字符串不会被当成身份字段 —— 见 _EMAILISH 的注释。

    ``report`` 非 None 时，每个**决定不动手**的分支都记一条判决标签（见 ScrubReport）。
    """
    replaced = 0
    node_id = node.get('id') if isinstance(node.get('id'), str) else ''
    # 只重新赋值已有键，不增删条目 —— 迭代中改值是安全的（对话 JSON 可能很大，
    # 不为逐节点复制一份 items 视图）。
    for key, value in node.items():
        if not isinstance(value, str) or not value or key in _IDENTITY_OPAQUE_KEYS:
            if report is not None:
                label = _value_declined_label(key=key, value=value, identity=identity)
                if label is not None:
                    report.note(label)
            continue
        if is_mirror_email(value):
            continue
        key_lower = key.lower()
        hints_email = key in _EMAIL_FIELDS or any(hint in key_lower for hint in _EMAIL_KEY_HINTS)
        if _EMAILISH.match(value) and (identity or hints_email):
            node[key] = mirror_email(node_id or value)
            replaced += 1
        elif key in _EMAIL_FIELDS:
            # 键名已经足够确定：值形状不像邮箱也照样合成，绝不能留空（见 _EMAIL_FIELDS）。
            synthesized = mirror_email(node_id or value)
            if synthesized != value:
                node[key] = synthesized
                replaced += 1
        elif identity and _PHONEISH.match(value) and not _DATEISH.match(value):
            node[key] = ""
            replaced += 1
        elif report is not None:
            # 走到这里 = 三个判据都没动手。理由由同一个函数给出，不在别处重写一遍。
            label = _value_declined_label(key=key, value=value, identity=identity)
            if label is not None:
                report.note(label)
    return replaced


def _identity_token_value(key, value):
    """R2：键名词根判据。命中返回替换后的值，否则 None（不动手）。

    只在身份节点内被调用（判定在 ``_scrub_identity_fields``）。四条豁免，每条都有理由：

    * ``None`` / dict / list → 不动手。身份字段是标量；把容器换成字符串会直接改坏
      JSON 形状（容器本身要继续往下走，见 ``_scrub_identity_fields`` 的递归）；
    * bool → 不动手。布尔值不承载身份文本，而 ``is_phone_verified`` 这类谓词恰好带
      词根，置空会把它从 true 改成 falsy；
    * 键名在 ``_IDENTITY_OPAQUE_KEYS`` 里 → 不动手。标识要原样回传上游
      （见 UNSCRUBBED_CASES 的 ``opaque_identifier_key``）；
    * 键名暗示是邮箱 → 交给 ``_scrub_identity_values`` 合成。这里置空会让
      `email_address` 这类字段变成空串，而空 email + 空 phone 正是官方前端抛错
      （并带走整块用户 UI）的那个形态 —— 见 `mirror_email` 与 `_EMAIL_FIELDS`。

    字符串与数字都替换（与 R1 一致：R1 也是只看键名、不看值的类型）。字符串用词根对应的
    合成值，数字一律置 0 —— 只为保住 JSON 类型（前端可能拿它做算术），不是为了保留数值。

    词根是**子串**匹配，因此会从严误伤：身份节点里叫 `picture_count` 的计数会被置 0。
    这个方向是刻意的 —— 误伤的代价是一个字段显示成 0 / "ChatGPT"，漏判的代价是持有者
    身份被镜像用户读到。
    """
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    if isinstance(value, str) and not value:
        return None
    if key in _IDENTITY_OPAQUE_KEYS:
        return None
    key_lower = key.lower()
    if key in _EMAIL_FIELDS or any(hint in key_lower for hint in _EMAIL_KEY_HINTS):
        return None
    for token, replacement in _IDENTITY_KEY_TOKENS.items():
        if token in key_lower:
            return replacement if isinstance(value, str) else 0
    return None


def _scrub_identity_fields(node, *, identity=False, report=None) -> int:
    """按 R1（字段名表）+ R2（身份键名词根）替换，返回被替换的字段数。

    ``identity`` 为真表示当前节点**就是**身份对象（/me、/settings、/user 的顶层，
    或 user/profile/account/owner 节点的直接子字段）：R1 与 R2 全量生效。

    返回计数**不**等于「体里有没有身份字段」：R3 / R4（值形状）在
    ``_scrub_identity_values`` 里，而且 R1–R4 之外的字段本来就可能带身份。识别器
    之外的残留由**这里和 `_scrub_identity_values` 在决定不动手时产出的标签**指认，
    不靠计数含混推断（``report`` 非 None 时收集）。

    节点范围也在这里判定并产标签：要么 ``identity_field_outside_identity_nodes``
    （非身份节点里一个在身份节点内会被替换的字段），要么
    ``identity_field_with_an_unrecognized_key``（身份节点内认不出的键名）。
    """
    replaced = 0
    if isinstance(node, dict):
        for key in list(node.keys()):
            if key in _GENERIC_IDENTITY_FIELDS and (identity or key.startswith('account_')):
                node[key] = _GENERIC_IDENTITY_FIELDS[key]
                replaced += 1
            elif identity:
                synthesized = _identity_token_value(key, node[key])
                if synthesized is None:
                    if report is not None and _unrecognized_identity_key(key, node[key]):
                        report.note(UNSCRUBBED_IDENTITY_FIELD_WITH_AN_UNRECOGNIZED_KEY)
                    replaced += _scrub_identity_fields(node[key], identity=key in _IDENTITY_NODE_KEYS,
                                                       report=report)
                else:
                    if synthesized != node[key]:
                        node[key] = synthesized
                    replaced += 1
            else:
                if report is not None and _key_declined_outside_identity_nodes(key, node[key]):
                    report.note(UNSCRUBBED_IDENTITY_FIELD_OUTSIDE_IDENTITY_NODES)
                replaced += _scrub_identity_fields(node[key], identity=key in _IDENTITY_NODE_KEYS,
                                                   report=report)
        replaced += _scrub_identity_values(node, identity=identity, report=report)
    elif isinstance(node, list):
        for item in node:
            replaced += _scrub_identity_fields(item, identity=identity, report=report)
    return replaced


def _scrub_json_container(payload, *, scope, path, report=None) -> int:
    """对已解析的 JSON 容器做脱敏，返回替换计数。"""
    replaced = _scrub_identity_fields(payload, identity=scope == SCRUB_SCOPE_IDENTITY,
                                      report=report)
    if scope == SCRUB_SCOPE_IDENTITY and _normalized_path(path) in _ME_PATHS:
        # /me 的 orgs 是另一处身份面（工作区名/描述），它不在身份节点列表里，
        # 因此单独处理。逐层判类型：上游给个列表也不该把 502 抛到用户面前
        # （旧实现在这里直接 .get()，body 是 JSON 列表时会 AttributeError → 502）。
        orgs = payload.get('orgs') if isinstance(payload, dict) else None
        data = orgs.get('data') if isinstance(orgs, dict) else None
        for org in (data if isinstance(data, list) else []):
            if not isinstance(org, dict):
                continue
            replaced += _scrub_identity_fields(org, identity=True, report=report)
            for field, value in (('title', 'ChatGPT'), ('description', '')):
                if field in org and org[field] != value:
                    org[field] = value
                    replaced += 1
    from gateway.chat_access import current
    if current() and isinstance(payload, dict):
        from gateway.identity import local_chat_session, project_chat_accounts
        normalized = _normalized_path(path)
        if normalized in _ME_PATHS:
            user = local_chat_session({})['user']
            payload['id'] = user['id']
            payload['email'] = user['email']
            if 'user_id' in payload:
                payload['user_id'] = user['id']
            replaced += 1
        elif (normalized.startswith(('backend-api/accounts/check/', 'backend-alt/accounts/check/'))
              or normalized in ('backend-api/accounts/optimized/check', 'backend-alt/accounts/optimized/check')):
            project_chat_accounts(payload)
            replaced += 1
    return replaced


def _warn_unparsable_json(content, *, path, content_type):
    """header 声称是 JSON、体却不是 JSON 容器：脱敏在体上无从下手。

    这是唯一一条「声称是 JSON 却没脱敏」的路径。旧实现在同样的响应上是**静默放行**
    （content-type 含子串就试解析，解析失败 except 后原样透传），至少这里留下一条
    可查的信号。空体（204 之类）与本来就不是 JSON 的 media type 都不算异常。
    告警里不放 body，路径只取前两段 —— 会话 id 一类的标识不进日志。
    """
    if not content or not _looks_like_json_media(content_type):
        return
    logger.warning("[identity_scrub] skipped: json content-type but body is not a json container "
                   f"path={_coarse_path(path)} content_type={_media_type(content_type)}")


def _scrub_response_body(content, *, scope, path, content_type, report=None):
    """按 scope 对响应体脱敏；返回最终内容。

    **没有替换任何字段时逐字节原样返回**：非身份响应不会被重新序列化，也就不会因为
    这一层判定而改变形状或顺序。

    判决（``report.verdict``）：动手了 → ``SCRUB_ACTED``；没动手 → 这里解析不出容器
    就记 ``body_not_a_json_container``，否则用 `_scrub_identity_fields` /
    `_scrub_identity_values` 在决定不动手时记下的标签；一条标签都没有才是
    ``nothing_recognizable``。**不再从「替换计数为 0」反推理由** —— 那正是上一版
    把「识别器都没认出来」和「体里本就没有身份字段」混成一件事的地方。
    """
    parsed, payload = _parse_json_body(content)
    if payload is None:
        if not parsed:
            _warn_unparsable_json(content, path=path, content_type=content_type)
        if report is not None:
            report.note(UNSCRUBBED_BODY_NOT_A_JSON_CONTAINER)
            report.settle(replaced=0)
        return content
    replaced = _scrub_json_container(payload, scope=scope, path=path, report=report)
    if report is not None:
        report.settle(replaced=replaced)
    if replaced:
        return json.dumps(payload, ensure_ascii=False)
    return content


@timed("rewrite")
def _rewrite_and_scrub(content, *, path, base_url, petrol, origin_host, seed_cookie, content_type,
                       sandbox_asset_prefix=True, report=None, request=None):
    """对上游 body 做 URL 改写 + 身份脱敏，返回最终字符串。

    与冷路径原逻辑完全一致，抽成独立函数供「缓存命中」与「缓存未命中」共用，
    保证改写（origin host / petrol）与脱敏（镜像用户身份字段）在两种路径下行为一致。

    ``sandbox_asset_prefix``：``/sandbox/`` 路由把前缀剥掉再出网，因而响应里指向
    ``/assets/*`` 的引用要补回前缀才打得中；connector 主机则是把沙箱挂在主机根上，
    补前缀反而会 404，故置 False。

    脱敏的判定见文件内「响应身份脱敏：判定必须是可枚举的」一节：范围由
    ``identity_scrub_decision`` 决定，是否 JSON 由响应体本身决定。

    ``report``：可选的判决记录（见 ScrubReport）。传了才收集标签 —— 判据本身在
    非身份节点上要多跑一遍形状扫描，生产路径不付这份开销。
    """
    if request is not None:
        from gateway.ws_relay import rewrite_history_socket_urls
        content = rewrite_history_socket_urls(content, path=path, request=request)
    if "public-api/" in path:
        content = (content
                   .replace("https://ab.chatgpt.com", f"{petrol}://{origin_host}")
                   .replace("https://cdn.oaistatic.com", f"{petrol}://{origin_host}")
                   .replace("webrtc.chatgpt.com", voice_host if voice_host else "webrtc.chatgpt.com")
                   .replace("files.oaiusercontent.com", file_host if file_host else "files.oaiusercontent.com")
                   .replace("chatgpt.com/ces", f"{origin_host}/ces")
                   )
    else:
        content = (content
                   .replace("https://ab.chatgpt.com", f"{petrol}://{origin_host}")
                   .replace("https://cdn.oaistatic.com", f"{petrol}://{origin_host}")
                   .replace("webrtc.chatgpt.com", voice_host if voice_host else "webrtc.chatgpt.com")
                   .replace("files.oaiusercontent.com", file_host if file_host else "files.oaiusercontent.com")
                   .replace("web-sandbox.oaiusercontent.com", f"{origin_host}/sandbox")
                   .replace("https://chatgpt.com", f"{petrol}://{origin_host}")
                   .replace("chatgpt.com/ces", f"{origin_host}/ces")
                   )
    if base_url == ECOSYSTEM_SANDBOX_BASE_URL and sandbox_asset_prefix:
        content = content.replace("/assets", "/sandbox/assets")
    # 定向脱敏：镜像用户（有 seed cookie）访问账号面 JSON 时，抹除已知身份字段，
    # 防止 catch-all 透传把账号持有者真实身份（email/name/phone 等）泄漏给镜像用户。
    # 范围判定与体判定都是纯函数（见本节开头的枚举），未替换任何字段时逐字节原样返回。
    scope, reason = identity_scrub_decision(seed_cookie=seed_cookie, path=path)
    if scope == SCRUB_SCOPE_NONE:
        if report is not None:
            report.note(reason)
            report.settle(replaced=0)
    else:
        content = _scrub_response_body(content, scope=scope, path=path,
                                       content_type=content_type, report=report)
    return content


# ---------------------------------------------------------------------------
# 上游响应的分流：有没有哪一支是**从不经过脱敏器**的。
#
# 这两支（流式 / 图片-音频-视频）的 body 是协议帧或二进制，原样转发。分流判据抽成
# 函数，路由的 if/elif 调用它 —— 于是「这一支不过脱敏器」这件事与
# `passthrough_verdict` 给出的标签出自同一个判据：改这个函数，路由与标签一起改。
#
# 未证明的部分：这条联系靠「路由调用同一个函数」维持，测试只钉住函数本身
# （test_passthrough_branch_names_every_branch_that_skips_the_scrubber）。有人另写
# 一个分支条件而不复用这个函数，测试发现不了。
# ---------------------------------------------------------------------------
_PASSTHROUGH_PLAIN = "plain"
_PASSTHROUGH_STREAM = "stream"
_PASSTHROUGH_BINARY = "binary"

_PASSTHROUGH_VERDICTS = {
    _PASSTHROUGH_STREAM: UNSCRUBBED_STREAMED_OR_BINARY_BODY,
    _PASSTHROUGH_BINARY: UNSCRUBBED_STREAMED_OR_BINARY_BODY,
}


def passthrough_branch(content_type) -> str:
    """上游响应走哪一支：plain（过脱敏器）/ stream / binary。

    判据与旧路由里的 `'stream' in ...` / `image|audio|video` 子串检查逐字一致
    （stream 先判，两者都命中时归 stream）。
    """
    if "stream" in content_type:
        return _PASSTHROUGH_STREAM
    if "image" in content_type or "audio" in content_type or "video" in content_type:
        return _PASSTHROUGH_BINARY
    return _PASSTHROUGH_PLAIN


def passthrough_verdict(content_type):
    """这一支对应的残留标签；plain 支返回 None（它要过脱敏器）。"""
    return _PASSTHROUGH_VERDICTS.get(passthrough_branch(content_type))


headers_reject_list = [
    "x-real-ip",
    "x-forwarded-for",
    "x-forwarded-proto",
    "x-forwarded-port",
    "x-forwarded-host",
    "x-forwarded-server",
    "cf-warp-tag-id",
    "cf-visitor",
    "cf-ray",
    "cf-connecting-ip",
    "cf-ipcountry",
    "cdn-loop",
    "remote-host",
    "x-frame-options",
    "x-xss-protection",
    "x-content-type-options",
    "content-security-policy",
    "host",
    "cookie",
    "connection",
    "content-length",
    "content-encoding",
    "x-middleware-prefetch",
    "x-nextjs-data",
    "purpose",
    "x-forwarded-uri",
    "x-forwarded-path",
    "x-forwarded-method",
    "x-forwarded-protocol",
    "x-forwarded-scheme",
    "cf-request-id",
    "cf-worker",
    "cf-access-client-id",
    "cf-access-client-device-type",
    "cf-access-client-device-model",
    "cf-access-client-device-name",
    "cf-access-client-device-brand",
    "x-middleware-prefetch",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-server",
    "x-real-ip",
    "x-forwarded-port",
    "cf-connecting-ip",
    "cf-ipcountry",
    "cf-ray",
    "cf-visitor",
]

headers_accept_list = [
    "openai-sentinel-chat-requirements-token",
    "openai-sentinel-proof-token",
    "openai-sentinel-turnstile-token",
    "openai-sentinel-arkose-token",
    "x-conduit-token",
    "x-openai-target-path",
    "x-openai-target-route",
    "x-oai-is",
    "x-oai-turn-trace-id",
    "accept",
    "authorization",
    "accept-encoding",
    "accept-language",
    "content-type",
    "oai-device-id",
    "oai-session-id",
    "oai-client-version",
    "oai-client-build-number",
    "oai-echo-logs",
    "oai-language",
    "oai-telemetry",
    "sec-ch-ua",
    "sec-ch-ua-arch",
    "sec-ch-ua-bitness",
    "sec-ch-ua-full-version",
    "sec-ch-ua-full-version-list",
    "sec-ch-ua-mobile",
    "sec-ch-ua-model",
    "sec-ch-ua-platform",
    "sec-ch-ua-platform-version",
    "sec-fetch-dest",
    "sec-fetch-mode",
    "sec-fetch-site",
]


async def get_real_req_token(token):
    from gateway.chat_access import current, credential
    if current():
        if token != current().owner:
            raise HTTPException(403, 'Wrong Chat context')
        return credential()
    req_token = get_req_token(token)
    if len(req_token) == 45 or req_token.startswith("eyJhbGciOi"):
        return req_token
    else:
        req_token = get_req_token("", token)
        if not req_token:
            from utils import store
            try:
                registered = store.get_user_auth_by_seed(token, strict=True)
            except store.StoreError:
                # 三条拒绝以前都是**无声**的：用户拿到 401/503，我们这边一行都没有。
                # 「已注册用户分不到号」是事故，「未注册调用方拿不到号」是常态，两者在
                # 日志里必须分得开 —— 判据就是 registered 这一位。
                logger.error(f"[account_alloc] phase=denied reason=store_unavailable "
                             f"registered=unknown seed={_anon_seed(token)}")
                raise HTTPException(503, 'Account allocation unavailable') from None
            if registered:
                logger.warning(f"[account_alloc] phase=denied reason=no_eligible_capacity "
                               f"registered=yes seed={_anon_seed(token)}")
                raise HTTPException(503, 'No eligible account capacity available')
            # 未注册调用方拿不到号是**常态**（匿名探测），不是降级：这里刻意不记 ——
            # 一条按请求触发的 info 会把它变成热路径上的噪音，而它回答不了任何问题。
            # 需要区分时看上面两条：registered=yes 的那条才是事故。
            raise HTTPException(401, 'No account available')
        return req_token


def resolve_seed_token(request: Request) -> str:
    """返回用户身份标识（SeedToken）：优先取 `token` cookie，回退到 Authorization 头。

    浏览器前端会把账号持有者抓取 logged_in HTML 时带出的 client-bootstrap JWT 塞进
    Authorization 头；若以它为准，所有用户会串号到同一账号。真正的用户身份是 `token` cookie。

    开发别名（``frontend-proof-*``）在这里一并被拒：HTML 入口的闸只挡浏览器，
    而本函数是每一条后端路由读取调用者身份的唯一入口（``gateway/account.py``、
    ``gateway/backend.py``、``gateway/f_conversation_gateway.py``、
    ``gateway/resource_proxy.py`` 都走这里）。别名是开发闸门专用的真实账号句柄，
    闸门关闭时必须在**读到身份的那一刻**就不存在，而不是等到页面或某一条链路去挡。
    """
    from gateway.chat_access import current
    if current():
        return current().owner
    seed = request.cookies.get("token", "").strip()
    if not seed:
        seed = request.headers.get("authorization", "").replace("Bearer ", "").strip()
    reject_development_alias(seed)
    return seed


# curl_cffi 走 Clash 代理时偶发 SSL_ERROR_SYSCALL / connection reset（GFW 对新建 TLS 连接 RST）。
# 浏览器靠静默重试 + keep-alive 复用连接所以稳定；镜像网关注每次请求都新建连接，需对幂等请求做轻量重试。
_TRANSIENT_NETWORK_MARKERS = (
    "ssl_error_syscall",
    "ssl_connect",
    "connection closed",
    "connection reset",
    "connection aborted",
    "connection refused",
    "timed out",
    "timeout",
    "recv failure",
    "send failure",
    "broken pipe",
    "network is unreachable",
    "remote end closed",
    "eof",
)


def _is_transient_network_error(exc) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_NETWORK_MARKERS)


@timed("upstream")
async def _request_with_retry(method, url, *, params, headers, cookies, data, max_attempts, client_factory,
                              path=""):
    """发上游请求；幂等请求遇到瞬时网络错误（SSL reset / 连接重置）时重建 client 重试。

    成功返回 (response, client)，client 保持打开（供流式响应 / background 关闭）；
    失败时内部已关闭所有 client 并 re-raise 原始异常。

    ``path`` 只进日志：重试是**成功留下**的那种降级（页面慢、偶发 502），
    「重试过但没有路径」与「没重试」在日志里长得一样，就没人能把它归到某个端点上。
    """
    last_exc = None
    for attempt in range(max_attempts):
        client = client_factory()
        try:
            r = await client.request(method, url, params=params, headers=headers,
                                     cookies=cookies, data=data, stream=True, allow_redirects=False)
            from utils.diagnostics import event
            event('upstream_response', upstream_status=r.status_code, attempt=attempt + 1)
            return r, client
        except BaseException as e:
            from utils.diagnostics import event
            event('upstream_exception', error_type=type(e).__name__, attempt=attempt + 1)
            # Cancellation happens before ownership reaches the response.
            # curl's timeout task otherwise keeps the abandoned session alive.
            with anyio.CancelScope(shield=True):
                await client.discard()
            if not isinstance(e, Exception):
                raise
            last_exc = e
            if attempt < max_attempts - 1 and _is_transient_network_error(e):
                logger.warning(
                    f"[retry] phase=transient path={_coarse_path(path)} method={method} "
                    f"attempt={attempt + 1}/{max_attempts} kind={type(e).__name__}"
                )
                await asyncio.sleep(0.4 * (attempt + 1))
                continue
            raise
    raise last_exc


def save_conversation(token, conversation_id, title=None):
    from gateway import chat_access
    if chat_access.current():
        return chat_access.save_conversation(token, conversation_id, title, generate_current_time())
    entry = globals.seed_map.get(token)
    if not isinstance(entry, dict):
        return False
    conversations = entry.setdefault("conversations", [])
    if not isinstance(conversations, list):
        conversations = entry["conversations"] = list(conversations) if isinstance(conversations, (tuple, set)) else []
    if conversation_id not in globals.conversation_map:
        conversation_detail = {
            "id": conversation_id,
            "title": title,
            "create_time": generate_current_time(),
            "update_time": generate_current_time(),
            # 会话历史跟号走：记录创建时的账号，切号后列表按当前账号过滤
            "account": globals.seed_map.get(token, {}).get("token", ""),
        }
        globals.conversation_map[conversation_id] = conversation_detail
    else:
        globals.conversation_map[conversation_id]["update_time"] = generate_current_time()
        if title:
            globals.conversation_map[conversation_id]["title"] = title
    if conversation_id not in conversations:
        conversations.insert(0, conversation_id)
    else:
        conversations.remove(conversation_id)
        conversations.insert(0, conversation_id)
    globals.persist_conversation(token, conversation_id)
    globals.persist_seed(token)
    # 会话内容已变（新消息），失效该会话详情缓存，避免后续 GET 命中旧内容
    resp_cache.invalidate_path_prefix(f"backend-api/conversation/{conversation_id}")
    if title:
        logger.info(f"Conversation ID: {conversation_id}, Title: {title}")
    return True


def _conversation_fields(payload):
    """从一条已解析的 SSE data 载荷里取出 (conversation_id, title)。

    上游有两种携带方式：首个事件的顶层键，以及 delta 事件 `v` 字典里的同名键。
    """
    conversation_id = payload.get("conversation_id")
    title = payload.get("title")
    v = payload.get("v")
    if isinstance(v, dict):
        conversation_id = conversation_id or v.get("conversation_id")
        title = title or v.get("title")
    return conversation_id, title


async def content_generator(r, token, history=True, *, remember_chat=None):
    """透传上游流，顺带记录会话 id/title。

    按 SSE 事件边界重组后再解析：raw chunk 可能被 TCP 任意切分（半个事件、
    粘包、UTF-8 多字节中间断开），按 chunk 前缀匹配会漏记或误记。事件本身原样
    下发（注释、[DONE]、EOF 处的残缺事件都不改动）。
    """
    conversation_id = None
    title = None
    track = history and len(token) != 45 and not token.startswith("eyJhbGciOi")
    async for event in iter_sse_events_async(r.aiter_content()):
        if track and (not conversation_id or not title):
            try:
                # 每个事件只解析一次，结果同时供顶层与 v 字典两种形态取值
                payload = extract_data_json(event)
                if payload is not None:
                    event_cid, event_title = _conversation_fields(payload)
                    if event_cid and not conversation_id:
                        conversation_id = event_cid
                        if remember_chat is not None:
                            remember_chat(conversation_id)
                        save_conversation(token, conversation_id)
                        title = (globals.conversation_map.get(conversation_id) or {}).get("title")
                    # 没有 conversation_id 就落库会写出无主记录，必须先等到 id
                    if event_title and not title and conversation_id:
                        title = event_title
                        save_conversation(token, conversation_id, title)
            except Exception:
                # Do not let bookkeeping break the upstream stream, but make a
                # failed ownership record observable without exposing IDs/tokens.
                logger.warning(
                    f"[conversation] record_failed seed={hashlib.sha256(str(token).encode()).hexdigest()[:12]} "
                    "reason=bookkeeping_error"
                )
        yield event


# ---------------------------------------------------------------------------
# Opt-in byte diff: what upstream sent vs what this process forwarded
# ---------------------------------------------------------------------------
# The mirror is not a transparent proxy.  This module alone rewrites the
# upstream's bytes in a couple of dozen places (hosts, resource paths, the
# sandbox base, the ``/assets`` prefix), and the routes above rewrite more.  So
# when a turn misbehaves, "upstream changed" and "our rewrite went stale" look
# the same from the outside, and nothing measured the difference.
#
# ``RELAY_DIFF=1`` measures it for conversation turns only: keep both sides of
# one turn's stream, compare them byte for byte, and log one structured record.
# Off by default -- it holds a copy of the upstream body, which the streaming
# path otherwise never does.
RELAY_DIFF_ENV = "RELAY_DIFF"

# Per-side capture bound.  A conversation turn is far below this; past it the
# comparison is reported as truncated rather than allowed to grow without limit.
RELAY_DIFF_MAX_BYTES = 1 << 20

# Characters of context reported on each side of a divergence.
RELAY_DIFF_CONTEXT_CHARS = 80

# "this field has nothing to report", as a printable token.
_MISSING = "-"

# What may never appear in that context, matched positively.  Everything here is
# a shape this product really handles: an access token or a Seed cookie is a JWT
# (``eyJ...``) or carries the ``sess-`` prefix, and a socket verify token reaches
# us as a query parameter.  A snippet that matches any of them is withheld
# outright: an offset without context is still a diagnosable fact, a leaked
# credential is not recoverable.
_RELAY_DIFF_SECRET_RE = re.compile(
    r"(?i)(bearer[\s:]|authorization|set-cookie|eyJ[A-Za-z0-9_\-]{8,}|sess-[A-Za-z0-9_\-]{8,}"
    r"|[?&][a-z0-9_]*(token|key|seed|verify|secret|signature)=|api[-_]?key|password)")


def relay_diff_enabled() -> bool:
    """Whether the operator asked for the byte diff (``RELAY_DIFF=1``)."""
    return (os.getenv(RELAY_DIFF_ENV) or "").strip() == "1"


def _relay_diff_context(side: bytes) -> str:
    """A redacted, printable view of one side of a divergence.

    Returns ``<withheld>`` whenever the bytes look like they carry a credential,
    so nothing secret can reach the log by way of a "helpful" diff.  Control
    characters become ``.`` and the result is bounded, which keeps the record a
    single grep-able line whatever the upstream sent.
    """
    text = side.decode("utf-8", errors="replace")
    if _RELAY_DIFF_SECRET_RE.search(text):
        return "<withheld>"
    return (text[:RELAY_DIFF_CONTEXT_CHARS]
            .replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
            .translate({code: "." for code in range(0x20)})
            .translate({0x7f: "."}))


def _relay_diff_prefix(upstream: bytes, forwarded: bytes) -> int:
    """Length of the common leading bytes, found in blocks then narrowed.

    Byte-at-a-time over a megabyte is slow enough to show up in a release path;
    comparing blocks first makes the common case (a long identical prefix) a
    handful of slice comparisons.
    """
    limit = min(len(upstream), len(forwarded))
    block = 4096
    index = 0
    while index < limit:
        end = min(index + block, limit)
        if upstream[index:end] == forwarded[index:end]:
            index = end
            continue
        while index < end and upstream[index] == forwarded[index]:
            index += 1
        return index
    return limit


class StreamDiff:
    """Both sides of one turn's byte stream, compared once at the end.

    ``upstream`` is what ``content_generator`` read from upstream; ``forwarded``
    is what this gateway handed on.  What sits between them is this gateway --
    for ``f_conversation`` that is the legacy-echo filter, for the catch-all
    route it is the streaming branch of ``chatgpt_reverse_proxy``.  Starlette,
    the ASGI server and nginx are downstream of the second measurement, so a
    rewrite happening there is not what this record can see.
    """

    __slots__ = ("enabled", "_upstream", "_forwarded", "truncated")

    def __init__(self, enabled=None):
        self.enabled = relay_diff_enabled() if enabled is None else bool(enabled)
        self._upstream = bytearray()
        self._forwarded = bytearray()
        self.truncated = False

    def _capture(self, side: bytearray, data: bytes):
        room = RELAY_DIFF_MAX_BYTES - len(side)
        if room <= 0:
            self.truncated = True
            return
        if len(data) > room:
            self.truncated = True
            data = data[:room]
        side += data

    def upstream(self, event: bytes):
        if self.enabled:
            self._capture(self._upstream, event)

    def forwarded(self, event: bytes):
        if self.enabled:
            self._capture(self._forwarded, event)

    def fields(self):
        """The ``phase=relay_diff`` tail, or None when the diff is off."""
        if not self.enabled:
            return None
        upstream, forwarded = bytes(self._upstream), bytes(self._forwarded)
        prefix = _relay_diff_prefix(upstream, forwarded)
        identical = len(upstream) == len(forwarded) and prefix == len(upstream)
        if identical:
            offset, upstream_ctx, forwarded_ctx = _MISSING, _MISSING, _MISSING
        else:
            offset = prefix
            upstream_ctx = _relay_diff_context(upstream[prefix:prefix + RELAY_DIFF_CONTEXT_CHARS])
            forwarded_ctx = _relay_diff_context(forwarded[prefix:prefix + RELAY_DIFF_CONTEXT_CHARS])
        return (f"enabled=yes "
                f"upstream_bytes={len(upstream)} "
                f"forwarded_bytes={len(forwarded)} "
                f"identical={'true' if identical else 'false'} "
                f"first_diff_at={offset} "
                f"captured={'truncated' if self.truncated else 'full'} "
                f"upstream_context=\"{upstream_ctx}\" "
                f"forwarded_context=\"{forwarded_ctx}\"")


async def _relay_diffed(events, path: str):
    """Forward ``events`` unchanged while measuring both sides of the stream.

    A pass-through generator wrapped around ``content_generator``, so the only
    thing it adds to the response is one log line at the end.  The record is
    emitted once per turn, when the stream ends for any reason -- including a
    client disconnect, which is when a truncated turn is most likely to be
    blamed on the upstream.
    """
    diff = StreamDiff()
    try:
        async for event in events:
            diff.upstream(event)
            diff.forwarded(event)
            yield event
    finally:
        fields = diff.fields()
        if fields is not None:
            # ``path`` is the route name this function is called with, never the
            # request's query string.
            logger.info(f"[reverse_proxy] phase=relay_diff path={path} {fields}")


@history_reads.invalidate_mutations
@generation_lifetime
async def chatgpt_reverse_proxy(request: Request, path: str):
    enforce_work_path(path)
    from utils import experience_runner
    research_task = experience_runner.bound_request(
        resolve_seed_token(request), request.method, path,
        conversation_payload(await request.body()) if request.method == 'POST' else None)
    if research_task is not None and request.method == 'POST':
        validated_control = await experience_runner.validate_control_resources(
            research_task, conversation_payload(await request.body()))
        request._body = json.dumps(validated_control).encode('utf-8')
    generation = request.method == "POST" and is_generation_path(path)
    body = conversation_payload(await request.body()) if generation else None
    if generation:
        from gateway.account_surface import enforce_personal_conversation
        enforce_personal_conversation(body)
        enforce_conversation_owner(body, resolve_seed_token(request))
    try:
        origin_host = request.url.netloc
        # TLS terminates at nginx. Paid/trial/free Chat contexts still need
        # the browser scheme, otherwise signed downloads become mixed content.
        from utils.client_ip import request_scheme
        petrol = request_scheme(request)

        params = dict(request.query_params)
        request_cookies = {}
        # 生态 widget 沙箱主机（见 is_connector_host 注释）：跨源 iframe 匿名拉取，
        # 既没有 seed cookie，路径也不是 /sandbox/ 那套前缀，须单独判定。
        connector_request = is_connector_host(request.headers.get("host", ""))
        # 改写用的 host：connector 主机上的响应里，`https://chatgpt.com` 指的是**父页面**
        # 所在的站点（widget 握手消息的 targetOrigin），不是 connector 主机自己。见
        # connector_site_host 注释。Location 改写仍用原 origin_host（跳转目标就在本主机上）。
        rewrite_host = connector_site_host(origin_host) if connector_request else origin_host
        # 静态资源（cdn/assets）走匿名公网 CDN，携带凭据反而触发 CDN 鉴权 403
        is_static_asset = not connector_request and resp_cache.public_asset_path(path)
        public_sandbox = not connector_request and path.startswith('cdn/sandbox/')
        if public_sandbox:
            path = path.removeprefix('cdn/')
        # 注入账号持有者的 session cookie（__Secure-next-auth.session-token / cf_clearance / oai-did），
        # 镜像用户浏览器没有这些 cookie，需由网关注入，chatgpt.com 才能正确认证
        # 例外：estuary/content 等 sig 签名端点，sig 本身已自足；注入 session cookie 会让上游
        # 拿签名与会话做一致性校验而冲突，返回 500（实测不带 cookie 时返回 200 image/png）。
        # 例外：静态资源也不注入——CDN 对带 session cookie 的请求直接 403。

        # headers = {
        #     key: value for key, value in request.headers.items()
        #     if (key.lower() not in ["host", "origin", "referer", "priority",
        #                             "oai-device-id"] and key.lower() not in headers_reject_list)
        # }
        headers = {
            key: value for key, value in request.headers.items()
            if (key.lower() in headers_accept_list)
        }
        if public_sandbox:
            headers.pop('authorization', None)

        # 目标：显式配置的上游。下面这几类端点各有自己的固定目标（匿名 CDN / 文件 CDN /
        # 沙箱），与账号上游配置无关，先按 path 判定；都不是才取配置的上游——
        # 显式留空 = 没有目标，本地 503，绝不回落 chatgpt.com。
        base_url = None
        context = None
        started = None
        if is_static_asset:
            headers.pop('authorization', None)
            base_url = "https://cdn.oaistatic.com"
            # 官网新版前端资源路径带 /cdn/ 前缀（/cdn/assets/xxx），cdn 上实际是 /assets/xxx
            path = path.replace("cdn/", "", 1)
        if not is_static_asset and "file-" in path and "backend-api" not in path:
            base_url = "https://files.oaiusercontent.com"
        if not is_static_asset and "v1/" in path:
            base_url = "https://ab.chatgpt.com"
        if not is_static_asset and "sandbox" in path:
            # 与 connector 主机走同一个常量，不另写字面量：两条路由本来就是同一个上游，
            # 写死一处会让「改上游」变成两次改动，也会让测试的替换只命中其中一条。
            base_url = ECOSYSTEM_SANDBOX_BASE_URL
            path = path.replace("sandbox/", "")
        if connector_request:
            # 置于最后：connector 主机优先级最高，且路径必须原样保留 ——
            # 沙箱文档在主机根上、/assets/* 也在根上，既不该剥 sandbox/ 前缀，
            # 也不该被上面的 CDN 静态资源规则拐走。
            base_url = ECOSYSTEM_SANDBOX_BASE_URL
        if base_url is None:
            try:
                base_url = pick_chatgpt_base_url()
            except UpstreamNotConfigured:
                raise HTTPException(status_code=503, detail="upstream not configured") from None

        # 本次响应是否取自生态沙箱上游 —— connector 主机与 `/sandbox/` 两条路由都算。
        # 留档与回放对两者一视同仁：同一个上游、同一份原文、同一个坏法。只给 connector
        # 接线的话，另一条路由会绕过留档直接白屏。
        sandbox_upstream = base_url == ECOSYSTEM_SANDBOX_BASE_URL

        def _rewrite_sandbox(raw, ctype):
            """生态沙箱响应的改写：冷路径与回放共用同一个闭包。

            共用不是省事，是正确性：留档存的是上游原文（见 gateway/sandbox_cache.py），
            回放时必须用**这一次请求**的站点域名重新改写，否则回放出来的 JS 里握手
            targetOrigin 会指回 ``https://chatgpt.com``，消息被浏览器当跨源丢掉、widget
            停在 24px —— 正是 `connector_site_host` 当初要修的那个 bug。

            `sandbox_asset_prefix` 取 `not connector_request`：两条路由拿的是同一份上游
            原文，差别只在这一处（资源引用要不要补 `/sandbox` 前缀），回放因此不会把
            A 路由的变体喂给 B 路由。
            """
            return _rewrite_and_scrub(
                raw, path=path, base_url=base_url, petrol=petrol,
                origin_host=rewrite_host, seed_cookie=seed_cookie,
                content_type=ctype, sandbox_asset_prefix=not connector_request, request=request)

        # 会话隔离：账号身份以 `token` cookie（SeedToken）为准，而非浏览器 Authorization 头里的
        # client-bootstrap JWT（那是账号持有者抓 HTML 时泄漏的凭据，会导致所有用户串号到同一账号）。
        # 静态资源早退：跳过 seed 解析与 Authorization 注入，匿名直连 CDN
        # connector 主机同理早退：它是跨源 iframe 匿名拉取的沙箱文档，本来就没有 seed，
        # 若走下面那条分支，空 seed 会在 enforce_tier 上被拒，面板直接白屏。
        # 原始 seed cookie（不含 Authorization 回退）：用于判断「镜像用户 vs 直连 API 客户端」，
        # 决定 catch-all JSON 是否做身份脱敏。
        if is_static_asset or connector_request or public_sandbox:
            seed_token = ""
            seed_cookie = browser_owner(request)
            req_token = ""
            access_token = None
        else:
            seed_token = resolve_seed_token(request)
            seed_cookie = browser_owner(request)
            if research_task is None:
                enforce_tier(seed_token)
            req_token = (experience_runner.execution_credential(research_task) if research_task
                         else await get_real_req_token(seed_token))
            from utils import store
            started = store.get_account_snapshot(token=req_token)
            access_token = await verify_token(req_token)
            try:
                req_token, access_token = current_frontend_request(started, req_token, access_token)
                context = await refresh_cached_frontend(req_token, access_token or '', get_fp(req_token).copy())
                if context:
                    access_token = context['session']['accessToken']
                req_token, access_token = current_frontend_request(started, req_token, access_token)
            except FrontendSessionError as exc:
                # 与 f_conversation 同因：503 必须留下可查的成因，消息本身不含凭据。
                logger.warning(f"[reverse_proxy] website session unavailable "
                               f"account={_anon_seed(req_token)} reason={exc}")
                raise HTTPException(status_code=503, detail='Account website session unavailable') from None
            if context and started is None:
                req_token = context.get('req_token', req_token)
            if "estuary" not in path and base_url == 'https://chatgpt.com':
                request_cookies = dict(context['cookies']) if context else get_session_cookie(req_token, access_token or '')
            if access_token:
                headers.update({"authorization": f"Bearer {access_token}"})
                account_id = decode_jwt_payload(access_token).get('https://api.openai.com/auth', {}).get('chatgpt_account_id')
                if account_id:
                    headers['chatgpt-account-id'] = account_id
                    if seed_cookie and path == 'backend-api/subscriptions':
                        params['account_id'] = account_id
        fp = get_fp(req_token).copy()

        session_id = hashlib.md5(req_token.encode()).hexdigest()

        proxy_url = fp.pop("proxy_url", None)
        # Public CDN assets need no account IP affinity. A cached anonymous
        # proxy can otherwise strand every CSS/JS request on one failed node.
        # Keep account and connector traffic on their existing bound routes.
        if is_static_asset:
            proxy_url = None
        impersonate = fp.pop("impersonate", "safari15_3")
        user_agent = fp.get("user-agent")
        # 只允许 HTTP 头白名单字段出网。fp 记录同时承载 antiban 浏览器画像
        # （screen/viewport/webgl 等嵌套结构）与路由元数据，整条 update 进去会让
        # curl_cffi 编码 dict 头抛 AttributeError → 502（准入之后组头的那一轮必崩）。
        headers.update(extract_header_fp(fp))

        headers.update({
            "accept-language": accept_language,
            "host": base_url.replace("https://", "").replace("http://", ""),
            "origin": base_url,
            "referer": f"{base_url}/"
        })
        if "v1/initialize" in path:
            headers.update({"user-agent": request.headers.get("user-agent")})
            if "statsig-api-key" not in headers:
                headers.update({
                    "statsig-sdk-type": "js-client",
                    "statsig-api-key": "client-tnE5GCU2F2cTxRiMbvTczMDT1jpwIigZHsZSdqiy4u",
                    "statsig-sdk-version": "5.1.0",
                    "statsig-client-time": int(time.time() * 1000),
                })

        remember_chat = None
        if generation:
            remember_chat = await enforce_work_policy(body, account=req_token, base_url=base_url,
                                      headers=headers, cookies=request_cookies,
                                      fp=get_fp(req_token).copy(), client_type=Client)
            await admit_generation(request, req_token, seed_token)
            proxy_url = admitted_proxy(request, proxy_url)

        data = await request.body()

        history = True
        if path.endswith("backend-api/conversation") or path.endswith("backend-alt/conversation"):
            try:
                req_json = json.loads(data)
                history = not req_json.get("history_and_training_disabled", False)
            except Exception:
                pass
            if force_no_history:
                history = False
                req_json = json.loads(data)
                req_json["history_and_training_disabled"] = True
                data = json.dumps(req_json).encode("utf-8")

        # 档位执行（Stage 2）：对 SaaS 注册用户（有 user_auth 行）执行模型门禁 + 额度上限。
        # 运营者 seed / 直传 token 无 user_auth 行 → fail-open 不设限。超限抛 403/429 向上返回。
        _chat_model = None
        if path.endswith("backend-api/conversation") or path.endswith("backend-alt/conversation"):
            try:
                _chat_model = (json.loads(data) or {}).get("model")
            except Exception:
                _chat_model = None
        # Public CDN and connector resources carry no account credential or
        # seed. Their anonymous transport must not enter the paid-owner check.
        if research_task is None and not is_static_asset and not connector_request and not public_sandbox:
            enforce_tier(seed_token, _chat_model)

        if "backend-api/sentinel/chat-requirements" in path and sentinel_proxy_url_list and not configs.enable_antiban:
            sentinel_proxy_url = random.choice(sentinel_proxy_url_list).replace("{}", session_id) if sentinel_proxy_url_list else None
            from utils.diagnostics import bind
            bind(proxy_id=hashlib.sha256((sentinel_proxy_url or 'direct').encode()).hexdigest()[:16])

            def _make_client(track=True):
                client = Client(proxy=sentinel_proxy_url)
                if track:
                    track_generation_client(request, client)
                return client
        else:
            proxy_url = proxy_url.replace("{}", session_id) if proxy_url else None
            from utils.diagnostics import bind
            bind(proxy_id=hashlib.sha256((proxy_url or 'direct').encode()).hexdigest()[:16])

            def _make_client(track=True):
                client = Client(proxy=proxy_url, impersonate=impersonate)
                if track:
                    track_generation_client(request, client)
                return client

        # Owner authorization and account readiness were checked above. Unlike
        # resp_cache, this cache is private to the exact entitlement/account.
        from utils.antiban import protection
        protected = configs.enable_antiban and req_token and not generation and path.startswith(('backend-api/', 'backend-alt/'))
        feature = protection.request_family(path, request.method,
            conversation_payload(await request.body()) if research_task and request.method == 'POST' else None,
            research=research_task is not None)
        history_key = None if research_task else history_reads.read_key(
            request.method, owner=seed_cookie,
            account=(started['account_id'] if not is_static_asset and started else _anon_seed(req_token)),
            base=base_url, path=path, query=tuple(sorted(params.items())),
            generation=chat_context().generation if chat_context() else 0)
        if history_key is not None:
            async def load_history():
                history_probe = None
                if protected:
                    wait, history_probe = protection.claim_probe(req_token, feature)
                    if wait:
                        return history_reads.Result(503, 'History temporarily unavailable',
                            {'retry-after': str(wait), 'content-type': 'text/plain'})
                history_client = None
                history_complete = False
                try:
                    upstream, history_client = await _request_with_retry(
                        request.method, f"{base_url}/{path}", params=params, headers=headers,
                        cookies=request_cookies, data=data, max_attempts=3,
                        client_factory=lambda: _make_client(track=False), path=path)
                    raw = await upstream.atext()
                    history_complete = True
                    if protected:
                        if upstream.status_code >= 400:
                            protection.report(req_token, feature, upstream.status_code, raw, upstream.headers)
                        elif 200 <= upstream.status_code < 300:
                            protection.success(req_token, feature, history_probe)
                    context = chat_context()
                    if context is None or context.is_trial:
                        record_usage(seed_token, req_token, _usage_kind(path))
                    if upstream.status_code >= 400:
                        logger.warning(f"[reverse_proxy] phase=upstream_status status={upstream.status_code} "
                                       f"method=GET path={_coarse_path(path)} base={base_url}")
                    history_headers = {k.lower(): v for k, v in upstream.headers.items() if k.lower() in
                                       ('content-type', 'retry-after', 'content-disposition')}
                    if upstream.status_code == 429 and protected:
                        from utils.antiban.circuit import parse_retry_after
                        # Advertise the actual local protection window too, so
                        # its expiry does not immediately lead into another denial.
                        history_headers['retry-after'] = str(max(
                            parse_retry_after(history_headers), protection.remaining(req_token, feature)))
                    return history_reads.Result(upstream.status_code, raw, history_headers)
                finally:
                    protection.release_probe(req_token, feature, history_probe)
                    if history_client is not None:
                        # A shared history load outlives an individual waiter.
                        with anyio.CancelScope(shield=True):
                            await (history_client.close() if history_complete else history_client.discard())
            result, source = await history_reads.read(history_key, load_history)
            if result.status == 200:
                from gateway.work_policy import remember_history_chat
                remember_history_chat(result.content, history_key.conversation_id,
                                      account=req_token, base_url=base_url, headers=headers)
            content = _rewrite_and_scrub(result.content, path=path, base_url=base_url,
                petrol=petrol, origin_host=rewrite_host, seed_cookie=seed_cookie,
                content_type=result.headers.get('content-type', ''), request=request)
            return Response(content=content, status_code=result.status,
                            headers={**result.headers, 'cache-control': 'no-store', 'x-history-cache': source})

        # 幂等请求（GET/HEAD/OPTIONS）遇到瞬时 SSL/连接重置自动重试，消除偶发 502
        # （如 GPT 图片 estuary/content、会话轮询 api/auth/session）
        max_attempts = 3 if request.method.upper() in ("GET", "HEAD", "OPTIONS") else 1
        # 账号级 / 公共资源缓存：models / accounts/check / 静态资源短期内不变，
        # 命中直接返回，省掉经代理节点的上游往返（页面加载 / 按钮渲染慢的根因）。
        cache_ttl = 0 if research_task else resp_cache.cacheable(path, request.method)
        cache_key = None
        if cache_ttl:
            cache_key = (req_token, path, tuple(sorted(params.items())),
                         resp_cache.account_revision(context))
            cached = resp_cache.get(cache_key)
            if cached is not None:
                if is_static_asset and isinstance(cached['content'], bytes):
                    return Response(content=cached['content'], status_code=cached['status'],
                                    headers={**cached['rheaders'], 'x-resp-cache': 'hit'})
                if sandbox_upstream:
                    # 沙箱上游的缓存头由我们定（见 CONNECTOR_CACHE_CONTROL）；
                    # 且原始 body 直接进统一出口 —— 命中内存缓存与冷路径下发的是同一份
                    # 字节，留档也照着它走。connector 主机的 `/assets/*` 正是走这条命中支
                    # 的主力路径。
                    return connector_asset_response(
                        cached["content"], base_url=base_url, path=path,
                        content_type=cached["rheaders"].get("content-type", ""),
                        status_code=cached["status"], request=request,
                        rewrite=_rewrite_sandbox)
                content = _rewrite_and_scrub(
                    cached["content"], path=path, base_url=base_url, petrol=petrol,
                    origin_host=rewrite_host, seed_cookie=seed_cookie,
                    content_type=cached["rheaders"].get("content-type", ""),
                    sandbox_asset_prefix=not connector_request, request=request,
                )
                out_headers = {
                    "cache-control": cached["rheaders"].get("cache-control", ""),
                    "content-type": cached["rheaders"].get("content-type", ""),
                    "expires": cached["rheaders"].get("expires", ""),
                    "content-disposition": cached["rheaders"].get("content-disposition", ""),
                    # 命中的是**我们**短期内存里的那份体，不是上游这一刻的答案：
                    # 用户看到的是旧模型列表 / 旧账号状态时，这一格是唯一能一眼分辨
                    # 「上游变了」与「我们缓存了」的判据（与 x-sandbox-cache 同一做法）。
                    # 只加在命中支：未命中是常态，逐请求写日志不值得（见 utils/resp_cache.py
                    # 的三条可缓存路径与各自 TTL）。
                    "x-resp-cache": "hit",
                }
                return Response(content=content, headers=out_headers, status_code=cached["status"])
        if protected:
            wait = protection.remaining(req_token, feature)
            if wait:
                raise HTTPException(503, 'Feature temporarily unavailable', headers={'Retry-After': str(wait), 'X-Antiban-Denial-Reason': 'cooldown'})
        feature_probe = None
        if protected:
            wait, feature_probe = protection.claim_probe(req_token, feature)
            if wait:
                raise HTTPException(503, 'Feature temporarily unavailable', headers={'Retry-After': str(wait), 'X-Antiban-Denial-Reason': 'cooldown'})
        client = None
        try:
            control_key = None
            if research_task is not None and request.method == 'POST':
                control_key, prior_control = protection.claim_control(research_task, conversation_payload(await request.body()))
                if prior_control:
                    from gateway.ws_relay import rewrite_control_socket_urls
                    prior_content = rewrite_control_socket_urls(prior_control['content'], path=path, request=request)
                    prior_content = _rewrite_and_scrub(
                        prior_content, path=path, base_url=base_url, petrol=petrol,
                        origin_host=rewrite_host, seed_cookie=seed_cookie,
                        content_type='application/json', sandbox_asset_prefix=not connector_request, request=request)
                    return Response(prior_content,
                                    status_code=prior_control['status'], media_type='application/json',
                                    headers={'cache-control': 'no-store'})
            if generation:
                record_generation_submission(request)
            r, client = await _request_with_retry(
                request.method, f"{base_url}/{path}", params=params, headers=headers,
                cookies=request_cookies, data=data, max_attempts=max_attempts, client_factory=_make_client,
                path=path,
            )
            track_generation_client(request, client)
            observe_generation_headers(request, r.headers)
            protection_detail = None
            if protected and r.status_code >= 400:
                if _is_textual_content(r.headers.get('content-type', '')):
                    protection_detail = await r.atext()
                protection.report(req_token, feature, r.status_code, protection_detail, r.headers)
            elif protected and 200 <= r.status_code < 300:
                protection.success(req_token, feature, feature_probe)
            # 用量统计：成功发起上游请求后计数（内存），周期 flush 落库
            # Durable attempts write one usage event with quota settlement.
            # Their start/poll/control HTTP requests are not extra experiences.
            paid_context = chat_context()
            if (research_task is None and not getattr(request.state.generation_trial, 'attempt_id', None)
                    and not (paid_context and not paid_context.is_trial)):
                record_usage(seed_token, req_token, _usage_kind(path))
            if r.status_code >= 400 and not sandbox_upstream:
                # 上游说「不」的这条路径此前一片空白：状态码由上游定、响应体原样下发，
                # 我们这一侧连一行都没有 —— 界面上是图片不显示 / 轮询没结果 / 按钮点了
                # 没反应，而排查只能靠猜。沙箱那一支已有自己的信号（x-sandbox-cache 与
                # [sandbox_cache] phase=miss），不在这里重复。
                #
                # 只在 >= 400 时触发：这是错误路径，不是热路径。代价要说清楚 —— 一个
                # 持续轮询坏端点的客户端会按它的轮询节奏重复这一行；换来的是「上游对
                # 哪个端点回了什么」第一次可查。3xx 不在此列（重定向那支有自己的处理）。
                logger.warning(f"[reverse_proxy] phase=upstream_status status={r.status_code} "
                               f"method={request.method} path={_coarse_path(path)} "
                               f"base={base_url}")
            # generation_lifetime also owns ordinary proxy responses: only
            # return a session after ASGI confirms the whole body was sent.
            background = None
            if r.status_code == 307 or r.status_code == 302 or r.status_code == 301:
                # We forward only Location, not the unconsumed redirect body.
                await client.discard()
                return Response(status_code=307,
                                headers={"Location": r.headers.get("Location")
                                .replace("ab.chatgpt.com", origin_host)
                                .replace("chatgpt.com", origin_host)
                                .replace("cdn.oaistatic.com", origin_host)
                                .replace("https", petrol)}, background=background)
            elif is_static_asset and not _is_textual_content(r.headers.get('content-type', '')):
                # Fonts/wasm commonly use application/octet-stream: that MIME
                # is binary data, not an SSE stream and must never use atext().
                body = await r.acontent()
                rheaders = {k.lower(): v for k, v in r.headers.items()
                            if k.lower() in ('content-type', 'cache-control', 'expires')}
                if cache_key and r.status_code == 200:
                    resp_cache.set(cache_key, {'content': body, 'status': 200,
                                              'rheaders': rheaders}, cache_ttl)
                return Response(content=body, headers=rheaders, status_code=r.status_code,
                                background=background)
            elif passthrough_branch(r.headers.get("content-type", "")) == _PASSTHROUGH_STREAM:
                logger.info(f"Request UA: {user_agent}")
                logger.info(f"Request impersonate: {impersonate}")
                conv_key = r.cookies.get("conv_key", "")
                # Only a generation response can establish a new conversation.
                # A status/polling stream must not grant ownership from its data.
                track_history = history and request.method == "POST" and path in (
                    "backend-api/conversation", "backend-alt/conversation")
                stream = content_generator(r, seed_token, track_history,
                    remember_chat=remember_chat if r.status_code == 200 else None)
                if path in ("backend-api/conversation", "backend-alt/conversation"):
                    # Conversation turns only, as the diff is scoped.  The bytes
                    # are forwarded untouched: a measurement that changed what it
                    # measures would be worse than none.
                    stream = _relay_diffed(stream, path)
                response = StreamingResponse(observe_generation_stream(request, stream), status_code=r.status_code,
                                  media_type=r.headers.get("content-type", ""),
                                  background=None if request.state.generation_admission is not None else background)
                response.set_cookie("conv_key", value=conv_key)
                return response
            elif passthrough_branch(r.headers.get("content-type", "")) == _PASSTHROUGH_BINARY:
                # curl_cffi 的 acontent() 会自动解压 gzip/br，需剥离原 content-encoding，
                # 否则浏览器拿到明文又按 br/gzip 解码，报 ERR_CONTENT_DECODING_FAILED
                rheaders = {k: v for k, v in r.headers.items()
                            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")}
                body = await r.acontent()
                if sandbox_upstream:
                    # 这一支原本**整份**透传上游头，是继承上游长 max-age 的第三条路径
                    # （另两条是缓存命中支与文本支）。connector 主机上没有二进制端点，
                    # 但只要上游哪天在这台主机上回一个图片，这条路径就会把它的
                    # max-age 一并带出去，所以同样换成我们的策略。
                    rheaders = {k: v for k, v in rheaders.items()
                                if k.lower() not in _INHERITED_CACHE_HEADERS}
                    return connector_asset_response(
                        body, base_url=base_url, path=path,
                        content_type=r.headers.get("content-type", ""),
                        status_code=r.status_code, request=request,
                        extra_headers=rheaders, background=background)
                response = Response(content=body, headers=rheaders,
                                        status_code=r.status_code, background=background)
                return response
            else:
                if path.endswith("backend-api/conversation") or path.endswith("backend-alt/conversation") or "/register-websocket" in path:
                    # 这一支刻意原样透传（不做 URL 改写），但**不能因此成为脱敏的缺口**：
                    # 非流式 conversation / register-websocket 的响应体同样是「账号持有者的
                    # 响应」，此前完全没过脱敏判定（第三条未覆盖的泄漏路径）。这里接上
                    # 同一条判定：scope 为 none 时连解析都不做，命中身份字段才重写 ——
                    # 没命中的响应逐字节不变，改动面被限制在「确实带身份字段」的响应上。
                    body = await r.acontent()
                    scope = identity_scrub_scope(seed_cookie=seed_cookie, path=path)
                    if scope != SCRUB_SCOPE_NONE:
                        body = _scrub_response_body(
                            body, scope=scope, path=path,
                            content_type=r.headers.get("content-type", ""))
                    response = Response(content=body, media_type=r.headers.get("content-type"),
                                        status_code=r.status_code, background=background)
                else:
                    content = await r.atext()
                    research_raw = content
                    if path == 'backend-api/conversation/init' and r.status_code == 200 and paid_context:
                        from utils import feature_quota_service
                        try:
                            quota_payload = json.loads(content)
                            feature_quota_service.ingest(paid_context.account_id, quota_payload)
                        except (ValueError, sqlite3.Error, store.StoreError) as exc:
                            # Optional observation failure must not break ordinary Chat initialization.
                            logger.warning(f'[quota] observation unavailable kind={type(exc).__name__}')
                        # Projection is required even when saving the observation fails.
                        # Never expose an entire car's remaining balance as a user's share.
                        try:
                            content = json.dumps(feature_quota_service.project_init(paid_context, json.loads(content)))
                        except ValueError:
                            pass  # Preserve malformed upstream payloads for the native error path.
                    protection.complete_control(control_key, r.status_code, content)
                    if research_task is not None and request.method == 'POST':
                        from gateway.ws_relay import rewrite_control_socket_urls
                        content = rewrite_control_socket_urls(content, path=path, request=request)
                    # 缓存慢上游 GET 的原始 body（改写/脱敏前的原文），命中时走同一条 _rewrite_and_scrub。
                    # 仅缓存 200 + 文本响应：错误状态码（403/429/500）不得污染缓存，二进制不得被 atext 破坏。
                    if cache_key and r.status_code == 200 and _is_textual_content(r.headers.get("content-type", "")):
                        resp_cache.set(cache_key, {
                            "content": content,
                            "status": r.status_code,
                            # 归一化小写键：命中路径要照着它回填 content-type。脱敏与否**不看**
                            # content-type（判据是响应体本身，见节首枚举），但它仍是下发头的一部分，
                            # 键大小写是 curl_cffi 库行为而非契约，显式归一化避免升级后头值丢失。
                            "rheaders": {k.lower(): v for k, v in r.headers.items()},
                        }, cache_ttl)
                    if sandbox_upstream:
                        # 原始 body 进统一出口：留档、改写、以及上游报错时的回放都由它定，
                        # 缓存头也归我们（不继承上游的长 max-age）。
                        return connector_asset_response(
                            content, base_url=base_url, path=path,
                            content_type=r.headers.get("content-type", ""),
                            status_code=r.status_code, request=request,
                            rewrite=_rewrite_sandbox, background=background)
                    content = _rewrite_and_scrub(
                        content, path=path, base_url=base_url, petrol=petrol,
                        origin_host=rewrite_host, seed_cookie=seed_cookie,
                        content_type=r.headers.get("content-type", ""),
                        sandbox_asset_prefix=not connector_request, request=request,
                    )
                    rheaders = dict(r.headers)
                    rheaders = {
                        "cache-control": rheaders.get("cache-control", ""),
                        "content-type": rheaders.get("content-type", ""),
                        "expires": rheaders.get("expires", ""),
                        "content-disposition": rheaders.get("content-disposition", ""),
                    }
                    response = Response(content=content, headers=rheaders,
                                        status_code=r.status_code, background=background)
                    if research_task is not None and request.method == 'GET':
                        response = experience_runner.delivery_response(research_task, response, research_raw)
                return response
        except HTTPException as e:
            if client is not None:
                await client.discard()
            raise HTTPException(status_code=e.status_code, detail=e.detail)
        except Exception as e:
            if client is not None:
                await client.discard()
            # 「上游不给」这条路径此前只留一个异常类名：用户看到的是 "Upstream request
            # failed"，而日志里看不出是哪个请求、打到哪个上游 —— 会话轮询超时与图片端点
            # 连不上长得一模一样。方法与粗粒度路径不含 query，会话 id 一类的标识不进日志；
            # base 是上游目标（CDN / 文件站 / 沙箱 / 账号站），不是凭据。
            logger.error(f"[reverse_proxy] phase=upstream_error kind={type(e).__name__} "
                         f"method={request.method} path={_coarse_path(path)} base={base_url}")
            if sandbox_upstream:
                # 「上游回了个错」与「上游连不上」是同一类故障的两种形态：一方 widget 的
                # 运行时依赖不可达。留档的字节在这里同样顶用。
                replayed = connector_last_known_good(
                    base_url, path, request=request, rewrite=_rewrite_sandbox,
                    reason=f"upstream_error={type(e).__name__}")
                if replayed is not None:
                    return replayed
            raise HTTPException(status_code=502, detail="Upstream request failed")
        finally:
            protection.release_probe(req_token, feature, feature_probe)
    except HTTPException as e:
        raise e
    except Exception as e:
        # 这句曾经只回一个 500 而不留任何成因，于是「网关自己崩了」和「上游不给」在日志里
        # 长得一模一样。类型 + 前 200 字足够定位，且不含凭据（异常文本来自我们自己的代码路径）。
        # 方法 + 粗粒度路径补齐「是哪个请求」—— 500 是用户可见的失败，没有它便无从归因。
        logger.error(f"[reverse_proxy] phase=failed method={request.method} "
                     f"path={_coarse_path(path)} error={type(e).__name__} detail={str(e)[:200]}")
        raise HTTPException(status_code=500, detail="Gateway request failed") from None
