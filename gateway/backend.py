import hashlib
import json
import random
import re
import time
import uuid

from fastapi import Request, HTTPException
from fastapi.responses import RedirectResponse, StreamingResponse, Response, JSONResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

import utils.globals as globals
from utils import resp_cache, store
from utils.antiban.guard import redact_proxy
from app import app
from chatgpt.authorization import verify_token
from chatgpt.fp import extract_header_fp, get_fp
from chatgpt.proofofWork import get_answer_token, get_config, get_requirements_token
from gateway.chatgpt import chatgpt_html
from gateway.work_policy import (conversation_payload, enforce_work_policy,
                                 enforce_conversation_owner, enforce_work_path)
from gateway.memory_policy import enforce_memory_settings
from gateway.conversation_scope import alias_normalize, body_conversation_id, coarse_path, \
    conversation_is_foreign, log_denied, path_conversation_ids
from gateway.ws_relay import advertised_websocket_url
from gateway.identity import build_session
from gateway import chat_access, account_surface
from gateway import resource_proxy
from gateway.reverseProxy import chatgpt_reverse_proxy, content_generator, get_real_req_token, headers_reject_list, \
    headers_accept_list, resolve_seed_token
from utils.Client import Client
from utils.client_ip import browser_origin
from utils.Logger import logger
from utils.configs import x_sign, turnstile_solver_url, pick_chatgpt_base_url, UpstreamNotConfigured, \
    no_sentinel, sentinel_proxy_url_list, api_prefix, \
    force_no_history

banned_paths = [
    "backend-api/accounts/logout_all",
    "backend-api/accounts/deactivate",
    "backend-api/payments",
    "backend-api/subscriptions",
    "backend-api/user_system_messages",
    "backend-api/memories",
    "backend-api/settings/clear_account_user_memory",
    "backend-api/accounts/mfa_info",
    "backend-api/accounts/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/invites",
    # 会话分享（实测端点：`POST backend-api/share/v2/create`）。上游的分享链接是**公开**的，
    # 而它在镜像上谁也打不开：`/share/<id>` 不在前端路径表里（那里只有 `c/<uuid>`），没有 Seed
    # 的访客拿到一行裸 JSON 401，已登录的镜像用户又被按 Seed 的会话归属挡在 404 上。也就是说
    # 分享出去的是一条**死链**。与其让用户把死链发给别人，不如在这里明确拒绝。
    # 真做匿名只读分享要另起一条只读渲染路径（不能把界面再代理一遍，那会把共享账号的侧栏、
    # 文件与记忆一并拖出去），已列入待办。
    "backend-api/share",
    "admin",
]
chatgpt_paths = ["c/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"]


def has_direct_access_token(token: str) -> bool:
    return len(token) == 45 or token.startswith("eyJhbGciOi")


def is_api_entry_path(path: str) -> bool:
    """路径是否落在 OpenAI 兼容 API 面上（``/{API_PREFIX}/v1/...``）。

    这是唯一一个「无 cookie + Bearer」调用方合法存在的地方：API 客户端用自带
    凭据认证，本来就不会带镜像的 ``token`` cookie。其余路径（``backend-api/*``、
    ``backend-alt/*``）都是镜像自己的前端面，必须按镜像用户的规则校验。
    """
    remainder = (path or "").strip("/")
    prefix = (api_prefix or "").strip("/")
    if prefix and (remainder == prefix or remainder.startswith(f"{prefix}/")):
        remainder = remainder[len(prefix):].lstrip("/")
    return remainder == "v1" or remainder.startswith("v1/")


def direct_access_exempt(path: str, seed: str, token: str) -> bool:
    """本次请求能否跳过镜像用户专属的强制检查（会话归属 + 封禁表）。

    判据是「无 seed cookie、Authorization 是直连 access token 形状、**且**路径
    落在 API 入口上」——豁免属于 API 面，不属于请求形状。理由是一条实测事实：
    2026-09-14 生产上无 cookie + JWT 形状的 Authorization 打
    ``backend-api/conversation/<id>`` 会被整块放行到上游，上游以
    ``unauthorized_unknown`` 401 回应——本网关的归属校验根本没跑，调用方给的
    token 被当成上游凭据用了。Cookie 与请求头由调用方自选，路径面不是；按面收窄
    之后，``backend-api/*`` / ``backend-alt/*`` 无论请求长什么样都要有可识别的
    seed，而 ``/{API_PREFIX}/v1/*`` 的 API 客户端照旧。
    """
    return not chat_access.current() and not seed and has_direct_access_token(token) and is_api_entry_path(path)


def _upstream_target_or_fail_closed() -> str:
    """上游目标；显式空 ``CHATGPT_BASE_URL`` → 本地 503。

    在本模块的路由里放在最前面：不读 Authorization、不解析凭据、不构造客户端，
    因此没有任何凭据或对话体可能被发到一个未配置的站点。旧实现回落
    ``https://chatgpt.com``，等于把外呼开关交回给一个没人配置过的默认值。
    """
    try:
        return pick_chatgpt_base_url()
    except UpstreamNotConfigured:
        raise HTTPException(status_code=503, detail="upstream not configured") from None


def _anon(value: str) -> str:
    """不可逆账号摘要：日志里只出现它，绝不出现 token 本身。

    token 前缀不算脱敏（可直接比对、跨请求关联账号），因此与
    ``refreshToken._anon`` / ``antiban.anon_id`` 同构，只用 sha256 前 12 位。
    """
    return hashlib.sha256((value or "").encode()).hexdigest()[:12]


def log_conversation_request_diagnostics(req_token, proxy_url, impersonate, user_agent):
    """记录出站请求的诊断事实——只记匿名摘要，不记凭据。

    ``req_token`` 是号池账号凭据（``resolve_seed_token`` → 账号 token），
    ``proxy_url`` 常内嵌 ``user:pass``，两者本身就是完整凭据。日志同时进
    ``utils/log_buffer``（管理后台「运行日志」面板，可下载、无脱敏），所以原值
    与「前 8 位」这类伪脱敏前缀都不得入日志。排查需要的区分度由
    匿名摘要 + 代理出口摘要提供，请求画像（UA / impersonate）原样保留。
    """
    logger.info(f"Request account: {_anon(req_token)}")
    logger.info(f"Request proxy: {redact_proxy(proxy_url)}")
    logger.info(f"Request UA: {user_agent}")
    logger.info(f"Request impersonate: {impersonate}")


def safe_exception_label(exc: Exception) -> str:
    """异常的可记录标签。

    第三方异常的 message 由库拼装，可能是**凭据原文**：代理串本身就是凭据，
    curl 在代理配置错误时会把整条 URL 回显进 message（实测
    ``Unsupported proxy syntax in 'http://user:pass@host:99999'``），因此只保留
    类名。本地自造的 HTTPException 保留状态码与 detail —— 这条路径上只有本地
    词表（见两处 ``raise HTTPException``），保留它们才能区分 sentinel / proof-of-work
    失败。

    这里的 ``detail`` 安全，是因为上面那句「本地词表」——换到 detail 来自上游的
    路径（如 ``gateway/share.py`` 的 ``detail=r.text``）就**不**安全，那里要用
    ``utils.antiban.guard.redacted_error_label``。
    """
    if isinstance(exc, HTTPException):
        return f"HTTPException status={exc.status_code} detail={exc.detail}"
    return type(exc).__name__


# 会话列表只返回前端真正消费的字段。存储条目里另有内部路由事实（`account` 就是号池
# 账号 token），而 PATCH 会把客户端 body 原样并进条目 —— 「条目里有什么」不是有界集合，
# 所以这里必须是白名单投影而不是黑名单剔除。
_CONVERSATION_LIST_FIELDS = (
    "id", "title", "create_time", "update_time", "is_archived",
    "conversation_template_id", "gizmo_id", "async_status",
)


def project_conversation(conversation: dict) -> dict:
    """Project a stored conversation entry onto the fields the list may expose."""
    return {field: conversation.get(field) for field in _CONVERSATION_LIST_FIELDS}


# 账号对象里会暴露持有者真实身份的字段 → 匿名化值。
# 仅用于 /backend-api/accounts/check 的 account 对象（此处字段语义明确，无歧义）。
_ACCOUNT_IDENTITY_FIELDS = {
    "account_email": "",
    "account_name": "ChatGPT",
    "email": "",
    "name": "ChatGPT",
    "first_name": "ChatGPT",
    "last_name": "",
    "phone_number": "",
    "picture": "",
}


def sanitize_account_object(account: dict) -> dict:
    """Anonymize one upstream account object in place.

    ``account_id`` / ``plan_type`` stay: they are the capability metadata the
    frontend keys on.  Everything that names the pool account holder is replaced,
    and ``account_user_id`` is normalized to the mirror's synthetic form so the
    holder's own user handle cannot be read back out of it.
    """
    account_id = account.get("account_id")
    account["account_user_id"] = f"user-chatgpt__{account_id}"
    for field, value in _ACCOUNT_IDENTITY_FIELDS.items():
        if field in account:
            account[field] = value
    return account


def sanitize_account_check(payload):
    """Anonymize every account object of an upstream accounts/check payload.

    Shared by every route that returns one of these payloads, so a new caller
    cannot re-open the identity leak by forgetting the scrub.
    """
    if not isinstance(payload, dict):
        return payload
    accounts = payload.get("accounts")
    if not isinstance(accounts, dict):
        return payload
    if chat_access.current():
        from gateway.identity import project_chat_accounts
        return project_chat_accounts(payload)
    for entry in accounts.values():
        account = entry.get("account") if isinstance(entry, dict) else None
        if isinstance(account, dict):
            sanitize_account_object(account)
    return payload


@app.get("/backend-api/accounts/check/v4-2023-04-27")
async def check_account(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    seed = chat_access.browser_owner(request)
    check_account_response = await chatgpt_reverse_proxy(request, "backend-api/accounts/check/v4-2023-04-27")
    # 只有真正无 seed cookie 的直连 API 客户端才放行上游（否则泄漏账号持有者真实身份）
    if has_direct_access_token(token) and not seed:
        return check_account_response
    else:
        check_account_str = check_account_response.body.decode('utf-8')
        check_account_info = json.loads(check_account_str)
        seed_entry = {} if chat_access.current() else globals.seed_map.setdefault(seed or token, {})
        for key in check_account_info.get("accounts", {}).keys():
            account = check_account_info["accounts"][key]["account"]
            account_id = account.get("account_id")
            seed_entry["user_id"] = account.get("account_user_id", "").split("__")[0]
            # 抹除 account 对象内其余 owner 标识字段，避免持有者真实身份泄漏给镜像用户
            sanitize_account_object(account)
        if not chat_access.current():
            globals.persist_seed_map()
        return sanitize_account_check(check_account_info)


@app.get("/backend-api/gizmos/bootstrap")
async def get_gizmos_bootstrap(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    if has_direct_access_token(token) or account_surface.is_exclusive():
        return await chatgpt_reverse_proxy(request, "backend-api/gizmos/bootstrap")
    else:
        return {"gizmos": []}


@app.get("/backend-api/gizmos/pinned")
async def get_gizmos_pinned(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    if has_direct_access_token(token) or account_surface.is_exclusive():
        return await chatgpt_reverse_proxy(request, "backend-api/gizmos/pinned")
    else:
        return {"items": [], "cursor": None}


@app.get("/public-api/gizmos/discovery/recent")
async def get_gizmos_discovery_recent(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    if has_direct_access_token(token) or account_surface.is_exclusive():
        return await chatgpt_reverse_proxy(request, "public-api/gizmos/discovery/recent")
    else:
        return {
            "info": {
                "id": "recent",
                "title": "Recently Used",
            },
            "list": {
                "items": [],
                "cursor": None
            }
        }


@app.get("/backend-api/gizmos/snorlax/sidebar")
async def get_gizmos_snorlax_sidebar(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    if has_direct_access_token(token) or account_surface.is_exclusive():
        return await chatgpt_reverse_proxy(request, "backend-api/gizmos/snorlax/sidebar")
    else:
        return {"items": [], "cursor": None}


@app.post("/backend-api/gizmos/snorlax/upsert")
async def get_gizmos_snorlax_upsert(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    if has_direct_access_token(token) or account_surface.is_exclusive():
        return await chatgpt_reverse_proxy(request, "backend-api/gizmos/snorlax/upsert")
    else:
        raise HTTPException(status_code=403, detail="Forbidden")


@app.get("/backend-api/subscriptions")
async def post_subscriptions(request: Request):
    response = await chatgpt_reverse_proxy(request, 'backend-api/subscriptions')
    token = request.headers.get('Authorization', '').replace('Bearer ', '')
    if has_direct_access_token(token) and not chat_access.browser_owner(request):
        return response
    if response.status_code != 200:
        return JSONResponse({'detail': 'Subscription information unavailable'},
                            status_code=response.status_code, background=response.background,
                            headers={'Cache-Control': 'no-store'})
    # Expose subscription state, never billing identities or payment methods.
    allowed = ('plan_type', 'seats_in_use', 'seats_entitled', 'active_until',
               'billing_period', 'will_renew', 'is_delinquent',
               'became_delinquent_timestamp', 'grace_period_end_timestamp')
    payload = json.loads(response.body)
    return JSONResponse({key: payload[key] for key in allowed if key in payload},
                        background=response.background, headers={'Cache-Control': 'no-store'})


@app.api_route("/backend-api/conversations", methods=["GET", "PATCH"])
async def get_conversations(request: Request):
    token = resolve_seed_token(request)
    seed = chat_access.browser_owner(request)
    # 会话归属校验不被请求形状绕过：豁免只属于 API 入口（见 direct_access_exempt），
    # 本路由是镜像前端面，所以列出的永远是本 seed 自己的会话。
    if direct_access_exempt(request.url.path, seed, token):
        return await chatgpt_reverse_proxy(request, "backend-api/conversations")
    if request.method == "GET":
        return local_conversation_list(request, token)
    else:
        raise HTTPException(status_code=403, detail="Forbidden")


def _query_int(request: Request, name: str, default: int) -> int:
    """Query param as int, falling back to the default on anything unusable.

    The collection answer is reachable through several paths now, so a junk
    `?limit=abc` must not turn into a 500 on any of them.
    """
    try:
        return int(request.query_params.get(name, default))
    except (TypeError, ValueError):
        return default


def local_conversation_list(request: Request, token: str) -> Response:
    """The mirror's own view of this Seed's conversations.

    Shared by the registered route and the catch-all, because the collection is
    reachable under more than one spelling (`conversations`, and the
    `backend-alt` alias that resolves to the same upstream endpoint).  Both must
    answer from the same data -- and neither may forward.

    Forwarding a collection to upstream is not an option on the mirror surface:
    it hands the caller the entire shared account's conversation list. Measured
    on a two-Seed shared account: 28 items returned, none of them the
    requester's, including conversations no mirror user ever created.
    """
    limit = _query_int(request, "limit", 28)
    offset = _query_int(request, "offset", 0)
    is_archived = request.query_params.get("is_archived", None)
    # Sidebar search arrives as a query on this same collection; answering it
    # with everything would be a wrong answer rather than a leak, but still a
    # wrong one. Filter on the field the search box actually shows.
    needle = (request.query_params.get("query") or "").strip().lower()
    # 会话历史跟号走：只列出当前账号（current_account）的会话，切号后旧会话自动隐藏
    context = chat_access.current()
    current_account = context.account_id if context else globals.seed_map.get(token, {}).get("token", "")
    rows = chat_access.history() if context else [globals.conversation_map.get(cid) for cid in
            globals.seed_map.get(token, {}).get("conversations", [])]
    items = []
    for conversation in rows:
        if not conversation:
            continue
        if not context and current_account and conversation.get("account") and conversation.get("account") != current_account:
            continue
        if is_archived == "true":
            if not conversation.get("is_archived", False):
                continue
        else:
            if conversation.get("is_archived", False):
                continue
        if needle and needle not in str(conversation.get("title") or "").lower():
            continue
        items.append(project_conversation(conversation))
    total = len(items)
    items = items[int(offset):int(offset) + int(limit)]
    conversations = {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_missing_conversations": False
    }
    return Response(content=json.dumps(conversations, indent=4), media_type="application/json")



@app.api_route("/backend-api/conversation/init", methods=["GET", "POST"])
async def initialize_conversation(request: Request):
    # Account-scoped initialization is not a saved conversation called "init".
    return await chatgpt_reverse_proxy(request, "backend-api/conversation/init")


@app.get("/backend-api/conversation/{conversation_id}")
async def update_conversation(request: Request, conversation_id: str):
    token = resolve_seed_token(request)
    seed = chat_access.browser_owner(request)
    # 直连 API 客户端的豁免只属于 API 入口（见 direct_access_exempt）；本路由是
    # 镜像前端面，因此「无 cookie + JWT 形状 Authorization」不再能跳过归属校验。
    is_direct = direct_access_exempt(request.url.path, seed, token)
    if not is_direct:
        # 镜像用户：归属校验必须发生在代理之前，未归属的会话一律 404（防跨 seed 越权）；
        # 用 .get 消除缺 seed 时的 KeyError。
        entry = chat_access.history_entry(seed or token)
        if conversation_id not in entry.get("conversations", []):
            # 拒绝必须留下成因：这条 404 到用户那里只表现为「会话打不开 / 删不掉」，
            # 而这一侧此前查无实据（见 conversation_scope.log_denied）。
            log_denied("detail", requester=seed or token,
                       conversation_id=conversation_id, path=request.url.path)
            raise HTTPException(status_code=404, detail="Conversation not found")

    conversation_details_response = await chatgpt_reverse_proxy(request,
                                                                f"backend-api/conversation/{conversation_id}")
    if chat_access.current():
        if 200 <= conversation_details_response.status_code < 300:
            details = json.loads(conversation_details_response.body)
            metadata = {key: details[key] for key in ('title', 'is_archived', 'is_visible')
                        if key in details and (isinstance(details[key], str) if key == 'title'
                                               else type(details[key]) is bool)}
            chat_access.update_conversation(conversation_id, metadata)
        return conversation_details_response
    if is_direct:
        return conversation_details_response
    else:
        conversation_details_str = conversation_details_response.body.decode('utf-8')
        conversation_details = json.loads(conversation_details_str)
        entry = chat_access.history_entry(seed or token)
        if conversation_id in entry.get("conversations", []) and conversation_id in globals.conversation_map:
            globals.conversation_map[conversation_id]["title"] = conversation_details.get("title", None)
            globals.conversation_map[conversation_id]["is_archived"] = conversation_details.get("is_archived",
                                                                                                False)
            globals.conversation_map[conversation_id]["conversation_template_id"] = conversation_details.get(
                "conversation_template_id", None)
            globals.conversation_map[conversation_id]["gizmo_id"] = conversation_details.get("gizmo_id", None)
            globals.conversation_map[conversation_id]["async_status"] = conversation_details.get("async_status",
                                                                                                 None)
            globals.persist_conversation_map()
        return conversation_details_response


@app.patch("/backend-api/conversation/{conversation_id}")
async def patch_conversation(request: Request, conversation_id: str):
    token = resolve_seed_token(request)
    seed = chat_access.browser_owner(request)
    # 同 GET：豁免只属于 API 入口，本路由的归属校验不可由请求形状跳过。
    is_direct = direct_access_exempt(request.url.path, seed, token)
    if not is_direct:
        entry = chat_access.history_entry(seed or token)
        if conversation_id not in entry.get("conversations", []):
            log_denied("detail_patch", requester=seed or token,
                       conversation_id=conversation_id, path=request.url.path)
            raise HTTPException(status_code=404, detail="Conversation not found")

    metadata = chat_access.conversation_metadata(await request.json()) if chat_access.current() else None
    patch_response = (await chatgpt_reverse_proxy(request, f"backend-api/conversation/{conversation_id}"))
    if not 200 <= patch_response.status_code < 300:
        return patch_response
    if chat_access.current():
        chat_access.update_conversation(conversation_id, metadata)
        resp_cache.invalidate_path_prefix(f"backend-api/conversation/{conversation_id}")
        return patch_response
    # PATCH（改标题/归档/删除）已改动会话内容，失效详情缓存，避免 30s 内 GET 命中旧内容
    resp_cache.invalidate_path_prefix(f"backend-api/conversation/{conversation_id}")
    if is_direct:
        return patch_response
    else:
        data = await request.json()
        entry = chat_access.history_entry(seed or token)
        if conversation_id in entry.get("conversations", []) and conversation_id in globals.conversation_map:
            if not data.get("is_visible", True):
                globals.conversation_map.pop(conversation_id)
                entry["conversations"].remove(conversation_id)
                globals.persist_seed_map()
            else:
                globals.conversation_map[conversation_id].update(data)
            globals.persist_conversation_map()
        return patch_response


@app.get("/backend-api/celsius/ws/user")
async def celsius_ws_user(request: Request):
    """Advertise the user socket, but pointed at this mirror.

    The official frontend opens this socket itself, at whatever host the
    response names.  Naming the upstream host means the browser dials the
    upstream -- which this product's users cannot reach, so the socket sits in
    CONNECTING forever and any turn upstream hands off dies on screen.  Naming
    our own host routes it through ``gateway/ws_relay.py`` instead.

    Declared here, among the explicit routes, rather than in the relay module:
    the catch-all below is greedy, so a route registered later never matches.
    """
    response = await chatgpt_reverse_proxy(request, "backend-api/celsius/ws/user")
    if chat_access.current():
        # Never return an upstream capability (including error bodies) when a
        # paid opaque-session request cannot obtain a safe local reference.
        if response.status_code != 200:
            raise HTTPException(502, 'Chat socket unavailable')
        try:
            payload = json.loads(response.body)
            url = advertised_websocket_url(payload.get('websocket_url'), request)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, 'Chat socket unavailable') from None
        return Response(content=json.dumps({'websocket_url': url}), media_type='application/json',
                        headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
    if response.status_code != 200 or b"websocket_url" not in (getattr(response, "body", b"") or b""):
        return response
    try:
        payload = json.loads(response.body)
        payload["websocket_url"] = advertised_websocket_url(payload.get("websocket_url", ""), request)
    except Exception as e:
        logger.warning(f"[ws_relay] could not rewrite websocket_url: {type(e).__name__}")
        return response
    return Response(content=json.dumps(payload), media_type="application/json",
                    headers={"Cache-Control": "no-store"})


@app.get("/backend-api/me")
async def get_me(request: Request):
    # The common proxy redacts profile identities while retaining the account's
    # business metadata (including email_domain_type used by upgrade entrypoints).
    return await chatgpt_reverse_proxy(request, "backend-api/me")


@app.get("/backend-api/tasks")
async def get_me(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    # This account-wide list has no verified per-Seed task filter yet. A mirror
    # bootstrap JWT must not bypass the existing Seed-only restriction.
    if account_surface.is_exclusive() or (has_direct_access_token(token) and not chat_access.browser_owner(request)):
        return await chatgpt_reverse_proxy(request, "backend-api/tasks")
    else:
        tasks = {
            "tasks": [],
            "cursor": None
        }
    return Response(content=json.dumps(tasks, indent=4), media_type="application/json")


def _mirror_unsupported(feature: str) -> None:
    """镜像对账号级功能的统一答复：明确「不支持」，而不是假装支持再返回空。

    「记忆」与「自定义指令」都是**账号级**的：真实数据属于号池里那个共享账号。
    转发等于把一个用户的记忆交到另一个用户眼前，写回更会污染所有共享者 ——
    所以对镜像用户恒答「没有 / 未启用」，并且**说出来**：否则「我们不支持」与
    「用户还没设置」在界面上、在日志里长得一模一样，而那正是这个产品最难查的一类故障。
    写入口本身已由 ``banned_paths`` 封死。
    """
    logger.info(f"[mirror_feature] phase=unsupported feature={feature} reason=shared_account_scope")


@app.get("/backend-api/user_system_messages")
async def get_me(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    if account_surface.is_exclusive() or len(token) == 45 or token.startswith("eyJhbGciOi"):
        return await chatgpt_reverse_proxy(request, "backend-api/user_system_messages")
    _mirror_unsupported("custom_instructions")
    # ``enabled: False`` 是诚实的答复：不是「开着但空的」，是「本镜像没有这一项」。
    user_system_messages = {
        "object": "user_system_message_detail",
        "enabled": False,
        "about_user_message": "",
        "about_model_message": "",
        "name_user_message": "",
        "role_user_message": "",
        "traits_model_message": "",
        "other_user_message": "",
        "disabled_tools": []
    }
    return Response(content=json.dumps(user_system_messages, indent=4), media_type="application/json")


@app.get("/backend-api/memories")
async def get_me(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    if len(token) == 45 or token.startswith("eyJhbGciOi"):
        return await chatgpt_reverse_proxy(request, "backend-api/memories")
    _mirror_unsupported("memory")
    # 容量给 0 而不是 10000：报一个我们不会兑现的额度，等于在界面上承诺一件事。
    memories = {"memories": [], "memory_max_tokens": 0, "memory_num_tokens": 0}
    return Response(content=json.dumps(memories, indent=4), media_type="application/json")


# @app.get("/backend-api/system_hints")
# async def get_me(request: Request):
#     token = request.headers.get("Authorization", "").replace("Bearer ", "")
#     if len(token) == 45 or token.startswith("eyJhbGciOi"):
#         return await chatgpt_reverse_proxy(request, "backend-api/system_hints")
#     else:
#         system_hints = {
#             "system_hints": [
#                 {
#                     "system_hint": "picture_v2",
#                     "name": "创建图片",
#                     "description": "Visualize ideas and concepts",
#                     "logo": "<svg fill=\"none\" viewBox=\"0 0 22 22\" xmlns=\"http://www.w3.org/2000/svg\"><path d=\"m16.902 2.304c0.8187-0.42416 1.787-0.23298 2.4072 0.38717 0.6201 0.62015 0.8113 1.5885 0.3872 2.4071-0.7866 1.5181-1.7193 2.8479-2.8417 4.0435 1.1284 1.4032 1.9764 2.8568 2.3346 4.2247 0.4175 1.5942 0.1834 3.2014-1.1994 4.3077-1.1107 0.8885-2.3588 0.7686-3.3556 0.3569-0.9702-0.4008-1.8307-1.1176-2.4214-1.6881-0.3641-0.3517-0.3742-0.932-0.0224-1.2962 0.3517-0.3641 0.932-0.3742 1.2961-0.0225 0.532 0.5139 1.195 1.0427 1.8477 1.3123 0.6261 0.2587 1.1004 0.2339 1.5103-0.094 0.6469-0.5176 0.8677-1.2794 0.5712-2.4116-0.2612-0.9974-0.9109-2.1738-1.8885-3.4132-0.5323 0.463-1.1008 0.9058-1.7087 1.3325-0.027 0.019-0.0546 0.0363-0.0828 0.0519-0.0568 0.6667-0.2811 1.2371-0.676 1.6918-0.4495 0.5176-1.0422 0.7951-1.6087 0.9495-0.903 0.2461-1.9839 0.2303-2.7726 0.2188-0.15178-0.0022-0.29274-0.0043-0.41953-0.0043-0.50626 0-0.91666-0.4104-0.91666-0.9166 0-0.1268-0.00206-0.2678-0.00427-0.4195-0.01149-0.7887-0.02725-1.8696 0.21885-2.7726 0.15439-0.56651 0.43185-1.1593 0.94945-1.6088 0.45468-0.39487 1.0252-0.61914 1.6919-0.67597 0.0156-0.02818 0.0329-0.05583 0.0518-0.0828 0.3644-0.51911 0.7406-1.0095 1.1309-1.4731-2.6496-1.4543-5.1975-1.3354-6.519-0.01387-0.88711 0.88711-1.2375 2.2875-0.92283 3.9656 0.31366 1.6728 1.2805 3.522 2.8674 5.1089 0.93686 0.9369 1.9491 1.5911 2.7771 2.0091 0.41354 0.2088 0.77359 0.3548 1.0457 0.4465 0.2037 0.0686 0.3205 0.0939 0.3634 0.1032 0.0226 0.0049 0.0246 0.0053 0.0078 0.0053 0.5063 0 0.9167 0.4104 0.9167 0.9167s-0.4104 0.9167-0.9167 0.9166c-0.2776 0-0.635-0.0961-0.9564-0.2044-0.36088-0.1216-0.8013-0.3022-1.2867-0.5473-0.96991-0.4896-2.1496-1.2517-3.2473-2.3493-1.814-1.814-2.9828-3.9868-3.3729-6.0675-0.38915-2.0754-0.01137-4.16 1.4284-5.5998 2.2489-2.249 5.9795-1.922 9.0975-0.06649 1.2458-1.2059 2.6376-2.1982 4.2389-3.0279zm-4.749 6.3774c0.4827 0.28036 0.8856 0.68317 1.1659 1.1659 2.0754-1.5631 3.5853-3.3452 4.7496-5.5925 0.0362-0.06982 0.0317-0.17995-0.0557-0.26737-0.0874-0.08741-0.1975-0.09189-0.2674-0.05572-2.2472 1.1644-4.0293 2.6743-5.5924 4.7496zm-2.9847 4.1507c0.65462 0.0034 1.2725-0.0135 1.8007-0.1575 0.3559-0.097 0.575-0.2311 0.7066-0.3827 0.1192-0.1373 0.2413-0.3736 0.2413-0.8378 0-0.757-0.6136-1.3707-1.3706-1.3707-0.4642 0-0.70058 0.1221-0.83784 0.2413-0.1516 0.1317-0.28575 0.3507-0.38276 0.7066-0.14395 0.5283-0.16088 1.1461-0.15742 1.8008z\" fill=\"currentColor\"/></svg>",
#                     "required_features": [
#                         "image_gen_tool_enabled"
#                     ],
#                     "required_models": [],
#                     "required_conversation_modes": [],
#                     "allow_in_temporary_chat": True,
#                     "composer_bar_button_info": None,
#                     "suggested_prompt": {
#                         "theme": "#512AEB",
#                         "title": "创建图片",
#                         "subtitle": "Visualize ideas and concepts",
#                         "sort_order": 2,
#                         "badge": None
#                     },
#                     "regex_matches": [
#                         "image"
#                     ]
#                 },
#                 {
#                     "system_hint": "search",
#                     "name": "搜索",
#                     "description": "在网上查找",
#                     "logo": "<svg width=\"24\" height=\"24\" viewBox=\"0 0 24 24\" fill=\"none\" xmlns=\"http://www.w3.org/2000/svg\" class=\"\"><path fill-rule=\"evenodd\" clip-rule=\"evenodd\" d=\"M2 12C2 6.47715 6.47715 2 12 2C17.5228 2 22 6.47715 22 12C22 17.5228 17.5228 22 12 22C6.47715 22 2 17.5228 2 12ZM11.9851 4.00291C11.9933 4.00046 11.9982 4.00006 11.9996 4C12.001 4.00006 12.0067 4.00046 12.0149 4.00291C12.0256 4.00615 12.047 4.01416 12.079 4.03356C12.2092 4.11248 12.4258 4.32444 12.675 4.77696C12.9161 5.21453 13.1479 5.8046 13.3486 6.53263C13.6852 7.75315 13.9156 9.29169 13.981 11H10.019C10.0844 9.29169 10.3148 7.75315 10.6514 6.53263C10.8521 5.8046 11.0839 5.21453 11.325 4.77696C11.5742 4.32444 11.7908 4.11248 11.921 4.03356C11.953 4.01416 11.9744 4.00615 11.9851 4.00291ZM8.01766 11C8.08396 9.13314 8.33431 7.41167 8.72334 6.00094C8.87366 5.45584 9.04762 4.94639 9.24523 4.48694C6.48462 5.49946 4.43722 7.9901 4.06189 11H8.01766ZM4.06189 13H8.01766C8.09487 15.1737 8.42177 17.1555 8.93 18.6802C9.02641 18.9694 9.13134 19.2483 9.24522 19.5131C6.48461 18.5005 4.43722 16.0099 4.06189 13ZM10.019 13H13.981C13.9045 14.9972 13.6027 16.7574 13.1726 18.0477C12.9206 18.8038 12.6425 19.3436 12.3823 19.6737C12.2545 19.8359 12.1506 19.9225 12.0814 19.9649C12.0485 19.9852 12.0264 19.9935 12.0153 19.9969C12.0049 20.0001 11.9999 20 11.9999 20C11.9999 20 11.9948 20 11.9847 19.9969C11.9736 19.9935 11.9515 19.9852 11.9186 19.9649C11.8494 19.9225 11.7455 19.8359 11.6177 19.6737C11.3575 19.3436 11.0794 18.8038 10.8274 18.0477C10.3973 16.7574 10.0955 14.9972 10.019 13ZM15.9823 13C15.9051 15.1737 15.5782 17.1555 15.07 18.6802C14.9736 18.9694 14.8687 19.2483 14.7548 19.5131C17.5154 18.5005 19.5628 16.0099 19.9381 13H15.9823ZM19.9381 11C19.5628 7.99009 17.5154 5.49946 14.7548 4.48694C14.9524 4.94639 15.1263 5.45584 15.2767 6.00094C15.6657 7.41167 15.916 9.13314 15.9823 11H19.9381Z\" fill=\"currentColor\"></path></svg>",
#                     "required_features": [
#                         "search"
#                     ],
#                     "required_models": [],
#                     "required_conversation_modes": [
#                         "primary_assistant"
#                     ],
#                     "allow_in_temporary_chat": True,
#                     "composer_bar_button_info": None,
#                     "suggested_prompt": None,
#                     "regex_matches": None
#                 },
#                 {
#                     "system_hint": "reason",
#                     "name": "推理",
#                     "description": "使用 o3-mini",
#                     "logo": "<svg fill=\"none\" viewBox=\"0 0 24 24\" xmlns=\"http://www.w3.org/2000/svg\"><path d=\"m12 3c-3.585 0-6.5 2.9225-6.5 6.5385 0 2.2826 1.162 4.2913 2.9248 5.4615h7.1504c1.7628-1.1702 2.9248-3.1789 2.9248-5.4615 0-3.6159-2.915-6.5385-6.5-6.5385zm2.8653 14h-5.7306v1h5.7306v-1zm-1.1329 3h-3.4648c0.3458 0.5978 0.9921 1 1.7324 1s1.3866-0.4022 1.7324-1zm-5.6064 0c0.44403 1.7252 2.0101 3 3.874 3s3.43-1.2748 3.874-3c0.5483-0.0047 0.9913-0.4506 0.9913-1v-2.4593c2.1969-1.5431 3.6347-4.1045 3.6347-7.0022 0-4.7108-3.8008-8.5385-8.5-8.5385-4.6992 0-8.5 3.8276-8.5 8.5385 0 2.8977 1.4378 5.4591 3.6347 7.0022v2.4593c0 0.5494 0.44301 0.9953 0.99128 1z\" clip-rule=\"evenodd\" fill=\"currentColor\" fill-rule=\"evenodd\"/></svg>",
#                     "required_features": [],
#                     "required_models": [
#                         "o1",
#                         "o3-mini"
#                     ],
#                     "required_conversation_modes": [
#                         "primary_assistant"
#                     ],
#                     "allow_in_temporary_chat": True,
#                     "composer_bar_button_info": {
#                         "disabled_text": "推理不可用",
#                         "tooltip_text": "思考后再回复",
#                         "announcement_key": "",
#                         "nux_title": "",
#                         "nux_description": "ChatGPT 可以先思考更长时间再回复，以便更好地回答您的重大问题。",
#                         "rate_limit_reached_text": None
#                     },
#                     "suggested_prompt": None,
#                     "regex_matches": None
#                 },
#                 {
#                     "system_hint": "canvas",
#                     "name": "画布",
#                     "description": "在写作和代码方面开展协作",
#                     "logo": "<svg width=\"24\" height=\"24\" viewBox=\"0 0 24 24\" fill=\"none\" xmlns=\"http://www.w3.org/2000/svg\"><path d=\"M2.5 5.5C4.3 5.2 5.2 4 5.5 2.5C5.8 4 6.7 5.2 8.5 5.5C6.7 5.8 5.8 7 5.5 8.5C5.2 7 4.3 5.8 2.5 5.5Z\" fill=\"currentColor\" stroke=\"currentColor\" stroke-linecap=\"round\" stroke-linejoin=\"round\"/><path d=\"M5.66282 16.5231L5.18413 19.3952C5.12203 19.7678 5.09098 19.9541 5.14876 20.0888C5.19933 20.2067 5.29328 20.3007 5.41118 20.3512C5.54589 20.409 5.73218 20.378 6.10476 20.3159L8.97693 19.8372C9.72813 19.712 10.1037 19.6494 10.4542 19.521C10.7652 19.407 11.0608 19.2549 11.3343 19.068C11.6425 18.8575 11.9118 18.5882 12.4503 18.0497L20 10.5C21.3807 9.11929 21.3807 6.88071 20 5.5C18.6193 4.11929 16.3807 4.11929 15 5.5L7.45026 13.0497C6.91175 13.5882 6.6425 13.8575 6.43197 14.1657C6.24513 14.4392 6.09299 14.7348 5.97903 15.0458C5.85062 15.3963 5.78802 15.7719 5.66282 16.5231Z\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\"/><path d=\"M14.5 7L18.5 11\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\"/></svg>",
#                     "required_features": [
#                         "canvas"
#                     ],
#                     "required_models": [],
#                     "required_conversation_modes": [],
#                     "allow_in_temporary_chat": False,
#                     "composer_bar_button_info": None,
#                     "suggested_prompt": {
#                         "theme": "#AF52DE",
#                         "title": "画布",
#                         "subtitle": "写作和编程",
#                         "sort_order": 3,
#                         "badge": None
#                     },
#                     "regex_matches": None
#                 },
#                 {
#                     "system_hint": "research",
#                     "name": "深入研究",
#                     "description": "对任何主题都有详细的见解",
#                     "logo": "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 24 24\" fill=\"none\"><path fill=\"currentColor\" fill-rule=\"evenodd\" d=\"M12.47 15.652a1 1 0 0 1 1.378.318l2.5 4a1 1 0 1 1-1.696 1.06l-2.5-4a1 1 0 0 1 .318-1.378Z\" clip-rule=\"evenodd\"/><path fill=\"currentColor\" fill-rule=\"evenodd\" d=\"M11.53 15.652a1 1 0 0 1 .318 1.378l-2.5 4a1 1 0 0 1-1.696-1.06l2.5-4a1 1 0 0 1 1.378-.318ZM17.824 4.346a.5.5 0 0 0-.63-.321l-.951.309a1 1 0 0 0-.642 1.26l1.545 4.755a1 1 0 0 0 1.26.642l.95-.309a.5.5 0 0 0 .322-.63l-1.854-5.706Zm-1.248-2.223a2.5 2.5 0 0 1 3.15 1.605l1.854 5.706a2.5 2.5 0 0 1-1.605 3.15l-.951.31a2.992 2.992 0 0 1-2.443-.265l-2.02.569a1 1 0 1 1-.541-1.926l1.212-.34-1.353-4.163L5 10.46a1 1 0 0 0-.567 1.233l.381 1.171a1 1 0 0 0 1.222.654l3.127-.88a1 1 0 1 1 .541 1.926l-3.127.88a3 3 0 0 1-3.665-1.961l-.38-1.172a3 3 0 0 1 1.7-3.697l9.374-3.897a3 3 0 0 1 2.02-2.285l.95-.31Z\" clip-rule=\"evenodd\"/><path fill=\"currentColor\" fill-rule=\"evenodd\" d=\"M12 12.5a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3ZM8.5 14a3.5 3.5 0 1 1 7 0 3.5 3.5 0 0 1-7 0Z\" clip-rule=\"evenodd\"/></svg>",
#                     "required_features": [],
#                     "required_models": [],
#                     "required_conversation_modes": [
#                         "primary_assistant"
#                     ],
#                     "allow_in_temporary_chat": False,
#                     "composer_bar_button_info": {
#                         "disabled_text": "深入研究不可用",
#                         "tooltip_text": "对任何主题都有详细的见解",
#                         "announcement_key": "oai/apps/hasSeenComposerCaterpillarButtonTooltip",
#                         "nux_title": "您的个人研究员",
#                         "nux_description": "使用 ChatGPT 来研究购物、大概念、科学问题等内容。[了解更多](https://openai.com/index/introducing-deep-research/)",
#                         "rate_limit_reached_text": "本月限额已用完"
#                     },
#                     "suggested_prompt": {
#                         "theme": "#0088FF",
#                         "title": "深入研究",
#                         "subtitle": "探索宏大主题",
#                         "sort_order": 1,
#                         "badge": "新"
#                     },
#                     "regex_matches": None
#                 }
#             ]
#         }
#     return Response(content=json.dumps(system_hints, indent=4), media_type="application/json")


@app.post("/backend-api/files")
async def create_file_upload(request: Request):
    """Create an upload slot, rewriting the upstream upload target to same-origin.

    Upstream answers with an Azure Blob URL on ``sdmntpr*.oaiusercontent.com``
    carrying a write-capable SAS signature.  Handing that to the browser sends the
    upload PUT straight out of the user's machine, bypassing the gateway and the
    account's bound egress proxy -- the one direction of the file flow that is not
    mirrored, while ``download_url`` already is.  We swap it for an opaque
    same-origin handle and do the PUT ourselves (see ``gateway.resource_proxy``).

    Direct API clients (access token, no seed cookie) are not browsing the mirror
    origin, so they keep the upstream URL untouched.
    """
    response = await chatgpt_reverse_proxy(request, "backend-api/files")
    seed = chat_access.browser_owner(request)
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    if has_direct_access_token(token) and not seed:
        return response
    if response.status_code != 200:
        return response
    try:
        payload = json.loads(response.body)
    except (ValueError, TypeError):
        return response
    upload_url = payload.get("upload_url")
    if not isinstance(upload_url, str) or not upload_url:
        return response

    seed_token = resolve_seed_token(request)
    req_token = await get_real_req_token(seed_token)
    handle = resource_proxy.register_upload_url(upload_url, seed_token, req_token)
    if handle is None:
        # Never expose an unknown signed upload target to the browser.  A new
        # upstream asset host must be explicitly allowlisted and proxied first.
        logger.error("[files] upload_url host not proxyable; refusing direct target")
        return JSONResponse({"detail": "upload target unavailable"}, status_code=502)
    # `request.url` 的 scheme 来自 ASGI scope，而生产上 TLS 在 nginx 终结 —— uvicorn 看到
    # 的是 http，于是回给浏览器一个 **http://** 的上传地址，而页面是 https：浏览器按混合
    # 内容**静默拦掉** PUT（CDP 实证 `blockedReason=mixed-content`），界面上只留一句
    # 「请检查网络设置」，把锅甩给用户网络。协议统一由 utils.client_ip 回答，与 websocket
    # 地址同一个来源（那份 docstring 说明它为什么不用 mailer 那条更严的规则）。
    # Host 缺失时退化成根相对地址 —— 浏览器按页面自身的协议解析，比给出一个错的绝对地址好。
    payload["upload_url"] = f"{browser_origin(request)}/backend-api/resource/upload/{handle}"
    return JSONResponse(payload, status_code=response.status_code,
                        background=response.background,
                        headers={"Cache-Control": "no-store"})


@app.post("/backend-api/edge")
async def edge():
    return Response(status_code=204)


@app.api_route("/api/auth/session", methods=["GET", "POST"])
async def auth_session(request: Request):
    """Return the bound website session; explicit refresh bypasses its hot cache."""
    from gateway.frontend_sync import get_frontend_context, current_frontend_request, FrontendSessionError
    token = resolve_seed_token(request)
    try:
        req_token = await get_real_req_token(token)
        started = store.get_account_snapshot(token=req_token)
        access_token = await verify_token(req_token) or ""
        req_token, access_token = current_frontend_request(started, req_token, access_token)
        if not access_token:
            raise HTTPException(status_code=401)
        context = await get_frontend_context(
            req_token, access_token, get_fp(req_token).copy(),
            refresh=request.query_params.get('refresh') == 'true')
        if context is None:
            raise FrontendSessionError('Website context needs revalidation')
    except HTTPException as exc:
        if exc.status_code == 503:
            # 这条链路是最后一个会把账号问题变成 503 却什么都不留下的地方：
            # 2026-09-14 排查 pro 账号不可用时，这里返回的 503 在日志里查不到成因。
            # 与 ``safe_exception_label`` 同一纪律 —— 只记匿名摘要与有界标签。
            logger.warning(f"[auth_session] 503 account={_anon(req_token)} "
                           f"reason={safe_exception_label(exc)}")
        return Response(content='{}', status_code=exc.status_code, media_type='application/json',
                        headers={'Cache-Control': 'no-store'})
    except FrontendSessionError as exc:
        logger.warning(f"[auth_session] 503 account={_anon(req_token)} "
                       f"reason={safe_exception_label(exc)}")
        return Response(content='{}', status_code=503, media_type='application/json',
                        headers={'Cache-Control': 'no-store'})
    from gateway.identity import local_chat_session
    session = local_chat_session(context['session'])
    return Response(content=json.dumps(session, ensure_ascii=False), media_type="application/json",
                    headers={'Cache-Control': 'no-store'})


if no_sentinel:
    openai_sentinel_tokens_cache = {}
    openai_sentinel_cookies_cache = {}

    @app.post("/backend-api/sentinel/chat-requirements")
    async def sentinel_chat_conversations(request: Request):
        # 显式空上游 = 本地 503，先于读凭据与任何客户端构造。
        host_url = _upstream_target_or_fail_closed()
        token = resolve_seed_token(request)
        req_token = await get_real_req_token(token)
        access_token = await verify_token(req_token)
        fp = get_fp(req_token).copy()
        proxy_url = fp.pop("proxy_url", None)
        impersonate = fp.pop("impersonate", "safari15_3")
        user_agent = fp.get("user-agent",
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0")

        proof_token = None
        turnstile_token = None

        # headers = {
        #     key: value for key, value in request.headers.items()
        #     if (key.lower() not in ["host", "origin", "referer", "priority", "sec-ch-ua-platform", "sec-ch-ua",
        #                             "sec-ch-ua-mobile", "oai-device-id"] and key.lower() not in headers_reject_list)
        # }
        headers = {
            key: value for key, value in request.headers.items()
            if (key.lower() in headers_accept_list)
        }
        headers.update(extract_header_fp(fp))
        headers.update({"authorization": f"Bearer {access_token}"})
        session_id = hashlib.md5(req_token.encode()).hexdigest()
        proxy_url = proxy_url.replace("{}", session_id) if proxy_url else None
        client = Client(proxy=proxy_url, impersonate=impersonate)
        if sentinel_proxy_url_list:
            sentinel_proxy_url = random.choice(sentinel_proxy_url_list).replace("{}", session_id) if sentinel_proxy_url_list else None
            clients = Client(proxy=sentinel_proxy_url, impersonate=impersonate)
        else:
            clients = client

        try:
            config = get_config(user_agent, session_id)
            p = get_requirements_token(config)
            data = {'p': p}
            for cookie in openai_sentinel_cookies_cache.get(req_token, []):
                clients.session.cookies.set(**cookie)
            r = await clients.post(f'{host_url}/backend-api/sentinel/chat-requirements', headers=headers, json=data, timeout=10)
            oai_sc = r.cookies.get("oai-sc")
            if oai_sc:
                openai_sentinel_cookies_cache[req_token] = [{"name": "oai-sc", "value": oai_sc}]
            if r.status_code != 200:
                raise HTTPException(status_code=r.status_code, detail="Failed to get chat requirements")
            resp = r.json()
            turnstile = resp.get('turnstile', {})
            turnstile_required = turnstile.get('required')
            if turnstile_required:
                turnstile_dx = turnstile.get("dx")
                try:
                    if turnstile_solver_url:
                        res = await client.post(turnstile_solver_url,
                                                json={"url": "https://chatgpt.com", "p": p, "dx": turnstile_dx, "ua": user_agent})
                        turnstile_token = res.json().get("t")
                except Exception as e:
                    logger.info(f"Turnstile ignored: {safe_exception_label(e)}")

            proofofwork = resp.get('proofofwork', {})
            proofofwork_required = proofofwork.get('required')
            if proofofwork_required:
                proofofwork_diff = proofofwork.get("difficulty")
                proofofwork_seed = proofofwork.get("seed")
                proof_token, solved = await run_in_threadpool(
                    get_answer_token, proofofwork_seed, proofofwork_diff, config
                )
                if not solved:
                    raise HTTPException(status_code=403, detail="Failed to solve proof of work")
            chat_token = resp.get('token')

            openai_sentinel_tokens_cache[req_token] = {
                "chat_token": chat_token,
                "proof_token": proof_token,
                "turnstile_token": turnstile_token
            }
        except Exception as e:
            logger.error(f"Sentinel failed: {safe_exception_label(e)}")

        return {
            "arkose": {
                "dx": None,
                "required": False
            },
            "persona": "chatgpt-paid",
            "proofofwork": {
                "difficulty": None,
                "required": False,
                "seed": None
            },
            "token": str(uuid.uuid4()),
            "turnstile": {
                "dx": None,
                "required": False
            }
        }


    @app.post("/backend-alt/conversation")
    @app.post("/backend-api/conversation")
    async def chat_conversations(request: Request):
        body = conversation_payload(await request.body())
        account_surface.enforce_personal_conversation(body)
        enforce_conversation_owner(body, resolve_seed_token(request))
        # 显式空上游 = 本地 503，先于读凭据、sentinel 与对话体转发。
        host_url = _upstream_target_or_fail_closed()
        token = resolve_seed_token(request)
        req_token = await get_real_req_token(token)
        access_token = await verify_token(req_token)
        fp = get_fp(req_token).copy()
        proxy_url = fp.pop("proxy_url", None)
        impersonate = fp.pop("impersonate", "safari15_3")
        user_agent = fp.get("user-agent",
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0")

        proof_token = None
        turnstile_token = None

        # headers = {
        #     key: value for key, value in request.headers.items()
        #     if (key.lower() not in ["host", "origin", "referer", "priority", "sec-ch-ua-platform", "sec-ch-ua",
        #                             "sec-ch-ua-mobile", "oai-device-id"] and key.lower() not in headers_reject_list)
        # }
        headers = {
            key: value for key, value in request.headers.items()
            if (key.lower() in headers_accept_list)
        }
        headers.update(extract_header_fp(fp))
        headers.update({"authorization": f"Bearer {access_token}"})
        remember_chat = await enforce_work_policy(body, account=req_token, base_url=host_url,
                                  headers=headers, cookies={}, fp=get_fp(req_token).copy(),
                                  client_type=Client)

        try:
            session_id = hashlib.md5(req_token.encode()).hexdigest()
            proxy_url = proxy_url.replace("{}", session_id) if proxy_url else None
            client = Client(proxy=proxy_url, impersonate=impersonate)
            if sentinel_proxy_url_list:
                sentinel_proxy_url = random.choice(sentinel_proxy_url_list).replace("{}", session_id) if sentinel_proxy_url_list else None
                clients = Client(proxy=sentinel_proxy_url, impersonate=impersonate)
            else:
                clients = client

            sentinel_tokens = openai_sentinel_tokens_cache.get(req_token, {})
            openai_sentinel_tokens_cache.pop(req_token, None)
            if not sentinel_tokens:
                config = get_config(user_agent, session_id)
                p = get_requirements_token(config)
                data = {'p': p}
                r = await clients.post(f'{host_url}/backend-api/sentinel/chat-requirements', headers=headers, json=data,
                                       timeout=10)
                resp = r.json()
                turnstile = resp.get('turnstile', {})
                turnstile_required = turnstile.get('required')
                if turnstile_required:
                    turnstile_dx = turnstile.get("dx")
                    try:
                        if turnstile_solver_url:
                            res = await client.post(turnstile_solver_url,
                                                    json={"url": "https://chatgpt.com", "p": p, "dx": turnstile_dx, "ua": user_agent})
                            turnstile_token = res.json().get("t")
                    except Exception as e:
                        logger.info(f"Turnstile ignored: {safe_exception_label(e)}")

                proofofwork = resp.get('proofofwork', {})
                proofofwork_required = proofofwork.get('required')
                if proofofwork_required:
                    proofofwork_diff = proofofwork.get("difficulty")
                    proofofwork_seed = proofofwork.get("seed")
                    proof_token, solved = await run_in_threadpool(
                        get_answer_token, proofofwork_seed, proofofwork_diff, config
                    )
                    if not solved:
                        raise HTTPException(status_code=403, detail="Failed to solve proof of work")
                chat_token = resp.get('token')
                headers.update({
                    "openai-sentinel-chat-requirements-token": chat_token,
                    "openai-sentinel-proof-token": proof_token,
                    "openai-sentinel-turnstile-token": turnstile_token,
                })
            else:
                headers.update({
                    "openai-sentinel-chat-requirements-token": sentinel_tokens.get("chat_token", ""),
                    "openai-sentinel-proof-token": sentinel_tokens.get("proof_token", ""),
                    "openai-sentinel-turnstile-token": sentinel_tokens.get("turnstile_token", "")
                })
        except Exception as e:
            logger.error(f"Sentinel failed: {safe_exception_label(e)}")
            return Response(status_code=403, content="Sentinel failed")

        params = dict(request.query_params)
        data = await request.body()
        request_cookies = dict(request.cookies)

        async def c_close(client, clients):
            if client:
                await client.close()
                del client
            if clients:
                await clients.close()
                del clients

        history = True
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

        background = BackgroundTask(c_close, client, clients)
        r = await client.post_stream(f"{host_url}{request.url.path}", params=params, headers=headers,
                                     cookies=request_cookies, data=data, stream=True, allow_redirects=False)
        rheaders = r.headers
        log_conversation_request_diagnostics(req_token, proxy_url, impersonate, user_agent)
        if x_sign:
            rheaders.update({"x-sign": x_sign})
        if 'stream' in rheaders.get("content-type", ""):
            conv_key = r.cookies.get("conv_key", "")
            response = StreamingResponse(content_generator(r, token, history,
                                         remember_chat=remember_chat if r.status_code == 200 else None), headers=rheaders,
                                         media_type=r.headers.get("content-type", ""), background=background)
            response.set_cookie("conv_key", value=conv_key)
            return response
        else:
            return Response(content=(await r.atext()), headers=rheaders, media_type=rheaders.get("content-type"),
                            status_code=r.status_code, background=background)


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD", "PATCH", "TRACE"])
async def reverse_proxy(request: Request, path: str):
    from gateway.account_surface import account_surface_response, enforce_account_settings
    await enforce_account_settings(request, path)
    enforce_work_path(path)
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    seed = chat_access.browser_owner(request)
    normalized_path = "/" + path.lstrip("/")
    if chat_access.current() and request.method == 'PATCH':
        alias = re.fullmatch(r'backend-alt/conversation/([^/]+)', path)
        if alias:
            return await patch_conversation(request, alias.group(1))
    # 镜像用户（存在 seed cookie）或非直连 access token 一律封禁；
    # 豁免只属于 API 入口（见 direct_access_exempt），因此 backend-api/* 与
    # backend-alt/* 无论请求形状如何（含「无 cookie + JWT 形状 Authorization」）
    # 都要过归属校验与封禁表，否则调用方等于握着一个选择退出检查的开关。
    if not direct_access_exempt(path, seed, token):
        requester = seed or resolve_seed_token(request)
        entry = chat_access.history_entry(requester)

        # 会话归属：按 UUID 形状取 id，**不按路径位置**。
        #
        # 被替换掉的那条规则是 ``conversation/([^/]+)``——它把 ``conversation/``
        # 后面那一段当作 id，于是在同一个函数里同时做错了两件事：复数路径
        # ``conversations/<id>`` 因正则要求紧跟 ``/`` 而完全不匹配（跨 Seed 泄漏），
        # 而 ``conversation/id/<id>`` 与 ``conversation/experimental/...`` 被读成
        # id 为 ``id`` / ``experimental``（每会话 29 次合法请求被自家闸 404，删除入口
        # 与整条自动补全链路因此一直是坏的）。
        #
        # 路径上的 id 必须**是本 Seed 的**（与 conversation 详情路由同一口径：
        # 未归属即 404）；请求体里的 id 只拒「已知属于别人」的（首轮新建没有 id，
        # 镜像有记录之前的历史也不能被误拒）。
        #
        # 但「是不是会话 id」这件事不能只由形状回答——UUID 形状在别的资源上同样出现
        # （文件、gizmo、邀请）。所以先按**路径族**确定这个位置放的是会话 id，再按
        # 形状把它取出来。修掉的是「按位置猜 id」，不是「认得出这是会话路径」。
        normalized = alias_normalize(path)
        await enforce_memory_settings(request, normalized)
        in_conversation_family = (
            normalized == "backend-api/conversation"
            or normalized.startswith("backend-api/conversation/")
            or normalized == "backend-api/conversations"
            or normalized.startswith("backend-api/conversations/")
        )
        owned = entry.get("conversations", [])
        if in_conversation_family:
            for conversation_id in path_conversation_ids(normalized):
                if conversation_id not in owned:
                    log_denied("path_ids", requester=requester,
                               conversation_id=conversation_id, path=request.url.path)
                    raise HTTPException(status_code=404, detail="Conversation not found")
            # 只在会话语义的方法上读请求体。``request.body()`` 会把整个 body 缓冲进内存，
            # 无条件调用等于把大文件上传也整份读下来。
            if request.method in ("POST", "PUT", "PATCH"):
                body_id = body_conversation_id(await request.body())
                if conversation_is_foreign(body_id, requester):
                    log_denied("body_id", requester=requester,
                               conversation_id=body_id, path=request.url.path)
                    raise HTTPException(status_code=404, detail="Conversation not found")

        # 集合端点一律不转发。
        #
        # ``backend-alt`` 与 ``backend-api`` 是同一批上游端点的两个名字，所以上面先归一
        # 再判；否则整族别名可以绕过每一条规则。实测：``/backend-alt/conversations``
        # 曾在两 Seed 共号上返回该上游账号的全部 28 条会话，其中没有一条属于请求者。
        # 转发任何 collection 都等于交出整个共享账号的会话列表，故镜像前端面上
        # 不存在「转发 collection」这个选项。
        #
        # 带 id 的路径不走这一条：那是会话详情，请求者已被上面判为拥有者，按原样转发。
        if in_conversation_family and not path_conversation_ids(normalized):
            if normalized.startswith("backend-api/conversations"):
                if request.method == "GET":
                    return local_conversation_list(request, requester)
                # 前端面不提供这个动作，但用户点下去只会看到一个 403 —— 拒绝的成因
                # 必须留下（这条路径与归属无关，所以不记账为 ownership 拒绝）。
                logger.warning(f"[path_gate] phase=denied reason=collection_method "
                               f"method={request.method} requester={_anon(requester)}")
                raise HTTPException(status_code=403, detail="Forbidden")

        # 封禁表按归一化后的路径匹配，别名族与主名同罪。
        for banned_path in banned_paths:
            if banned_path == "backend-api/user_system_messages" and account_surface.is_exclusive():
                continue
            if re.match(banned_path, path) or re.match(banned_path, normalized):
                # 封禁是有意的，但「意图」不写在日志里就查不出来：用户看到 403，
                # 我们看不到是哪条名单、哪个路径。名单是本地固定词表，不是凭据；
                # 路径含会话 id 时只取前两段。
                logger.warning(f"[path_gate] phase=denied reason=banned_path rule={banned_path} "
                               f"method={request.method} requester={_anon(requester)} "
                               f"path={coarse_path(normalized_path)}")
                raise HTTPException(status_code=403, detail="Forbidden")


    # Statsig/Datadog 遥测（/ces/*）：直接短路返回 202，避免转发到上游造成日志噪音与账号遥测泄漏
    if normalized_path.startswith("/ces/"):
        return Response(status_code=202)

    # 如果后台路径没有命中显式 admin 路由，说明 nginx / API_PREFIX 映射大概率错了。
    if "/admin/" in normalized_path or normalized_path.endswith("/admin"):
        raise HTTPException(
            status_code=404,
            detail="Admin route mismatch: check API_PREFIX and nginx slug mapping.",
        )

    # Personal spaces need the same sanitized bootstrap and UI policy as Chat.
    # Raw upstream HTML can switch the selected account and redirect on reload.
    if (request.method == 'GET' and path.split('/')[0] in account_surface.SHARED_PAGES
            and account_surface.is_exclusive() and 'text/html' in request.headers.get('accept', '')):
        return await chatgpt_html(request)

    for chatgpt_path in chatgpt_paths:
        if re.match(chatgpt_path, path):
            return await chatgpt_html(request)

    account_response = account_surface_response(path, request.method)
    if account_response is not None:
        return account_response

    return await chatgpt_reverse_proxy(request, path)
