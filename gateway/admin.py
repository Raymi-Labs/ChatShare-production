import json
import os
import re
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlencode

from fastapi import File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from app import app, templates
from utils.Client import Client
from utils.configs import (
    admin_password,
    admin_ip_whitelist,
    admin_ip_whitelist_bypass_file,
    admin_ip_whitelist_dryrun,
    admin_trust_proxy,
    api_prefix,
    authorization_list,
    user_trusted_proxies,
)
import utils.client_ip as client_ip
import utils.configs as configs
from utils.Logger import logger
from utils.routing import (
    build_group_assignments,
    detect_token_type,
    get_dashboard_payload,
    get_routing_config,
    remove_account_binding,
    save_routing_config,
    sync_bindings_to_fp,
    update_account_meta,
    update_single_binding,
)
import utils.globals as globals
import utils.audit as audit
import utils.entitlements as entitlements
import utils.payment as payment
import utils.payment_reconcile as payment_reconcile
import utils.plans as plans
import utils.store as store
import utils.trials as trials
from chatgpt.refreshToken import rt2ac

ADMIN_COOKIE_NAME = "admin_auth"
ADMIN_COOKIE_MAX_AGE = 8 * 60 * 60
MAX_UPLOAD_BYTES = 2 * 1024 * 1024  # 2MB
ALLOWED_IMPORT_EXTENSIONS = {"txt", "json"}
rate_limit_buckets = defaultdict(deque)
failed_login_buckets = defaultdict(deque)

if not admin_password:
    logger.warning(
        "[admin] ADMIN_PASSWORD is NOT configured. "
        "Admin backend endpoints are disabled for safety. "
        "Set ADMIN_PASSWORD to a strong independent secret (do NOT reuse AUTHORIZATION)."
    )
elif authorization_list and admin_password in authorization_list:
    logger.warning(
        "[admin] ADMIN_PASSWORD is identical to one of AUTHORIZATION entries. "
        "Use a distinct secret to avoid privilege escalation via API key leakage."
    )

if admin_trust_proxy:
    logger.warning(
        "[admin] ADMIN_TRUST_PROXY is obsolete: the whitelist now resolves the client IP "
        "through USER_TRUSTED_PROXIES (same path as the user-facing rate limits). The old "
        "behaviour read the leftmost X-Forwarded-For entry, which any client can forge. "
        "Set USER_TRUSTED_PROXIES=<reverse-proxy egress IP> instead; the admin whitelist "
        "will then see the real client IP."
        + ("" if user_trusted_proxies else
           " USER_TRUSTED_PROXIES is currently empty, so only the TCP peer IP is used.")
    )


def admin_home_path():
    """登录后落点：系统总览（§4.0 的第一页），不是某一个具体管理面。"""
    if api_prefix:
        return f"/{api_prefix}/admin"
    return "/admin"


def admin_login_path():
    if api_prefix:
        return f"/{api_prefix}/admin/login"
    return "/admin/login"


def get_admin_secrets():
    """管理后台专用密码集合。

    安全要求：
      - 必须独立配置 ADMIN_PASSWORD，不再回退到 AUTHORIZATION；
      - 未配置时返回空列表 → require_admin_auth / 登录接口一律 403。
    """
    if admin_password:
        return [admin_password]
    return []


def get_client_key(request: Request):
    """后台的客户端 IP —— 与用户侧注册/登录限流共用同一套真实 IP 解析。

    以前这里自带一套 XFF 处理（``ADMIN_TRUST_PROXY`` 布尔开关 + 取 ``X-Forwarded-For``
    最左段）。那套有两个后果：反代后所有人被算成同一个 IP（白名单与限流一起失真），
    且最左段是客户端可写的 —— 自带 ``X-Forwarded-For: <白名单里的 IP>`` 就能直接穿过
    后台白名单。现在统一走 :mod:`utils.client_ip`（XFF 只能从右往左逐跳剥、只有
    ``USER_TRUSTED_PROXIES`` 里声明过的对端才可信），后台不再有独立的 IP 判定。
    """
    return client_ip.client_ip(request)


def _is_ip_whitelisted(request: Request) -> bool:
    """检查客户端 IP 是否在白名单。空白名单 = 全放行（与加固前完全一致）。"""
    if not admin_ip_whitelist:
        return True
    return client_ip.ip_in_rules(get_client_key(request), admin_ip_whitelist)


def _whitelist_bypassed() -> bool:
    """紧急旁路是否生效（见 :data:`configs.admin_ip_whitelist_bypass_file`）。

    这是**唯一**一条不依赖后台本身、也不依赖网络的解封路径：被自己关在门外时后台打不
    开，而改 ``.env`` 要重启；在服务器上 ``docker exec`` 建一个文件是即时的。代价是它
    会让白名单整个失效，所以每次请求都打 WARNING，且容器一重启就没了。
    """
    path = admin_ip_whitelist_bypass_file
    if not path:
        return False
    if os.path.exists(path):
        logger.warning(
            f"[admin-ipwl] BYPASS FILE PRESENT ({path}) — the IP whitelist is NOT enforced. "
            f"Remove it to re-arm: docker exec chat-mirror rm -f {path}"
        )
        return True
    return False


def require_ip_whitelist(request: Request):
    """IP 白名单检查：不在白名单的直接 403，连登录页都看不到。

    三种「不拦」的情形，每一种都是有意选的失败方向：

      - 白名单为空 —— 未配置 = 与加固前完全一致，不因为少填一个变量就把后台关掉；
      - 旁路文件存在 —— 明确的人工解封，带 WARNING；
      - ``ADMIN_IP_WHITELIST_DRYRUN`` —— 判定照做、只记日志。启用白名单前用它对着真实
        请求确认自己的出口 IP 在名单内，比事后从日志里捞「被拒的是谁」安全得多。

    拒绝时那条日志带上**解析后的客户端 IP**：被关在门外时后台进不去，只能
    ``docker logs chat-mirror | grep admin-ipwl`` 从服务器侧看自己是谁。
    """
    if not admin_ip_whitelist:
        return
    resolved = get_client_key(request)
    if _whitelist_bypassed():
        return
    if _is_ip_whitelisted(request):
        if admin_ip_whitelist_dryrun:
            logger.info(f"[admin-ipwl] allow {resolved} (peer={client_ip.peer_ip(request)})")
        return
    if admin_ip_whitelist_dryrun:
        logger.warning(
            f"[admin-ipwl] DRYRUN: would deny {resolved} "
            f"(peer={client_ip.peer_ip(request)}) — not blocking, DRYRUN is on"
        )
        return
    logger.warning(f"[admin-ipwl] 拒绝 IP: {resolved} (peer={client_ip.peer_ip(request)})")
    raise HTTPException(
        status_code=403,
        detail="Forbidden: your IP is not whitelisted for admin backend",
    )


def check_rate_limit(bucket_key, limit, window_seconds):
    now = time.time()
    bucket = rate_limit_buckets[bucket_key]
    while bucket and now - bucket[0] > window_seconds:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(status_code=429, detail="Too many admin requests")
    bucket.append(now)


def record_failed_login(client_key):
    now = time.time()
    bucket = failed_login_buckets[client_key]
    while bucket and now - bucket[0] > 600:
        bucket.popleft()
    bucket.append(now)


def ensure_login_not_locked(client_key):
    now = time.time()
    bucket = failed_login_buckets[client_key]
    while bucket and now - bucket[0] > 600:
        bucket.popleft()
    if len(bucket) >= 5:
        raise HTTPException(status_code=429, detail="Too many failed login attempts")


def is_admin_authorized(request: Request):
    cookie_token = request.cookies.get(ADMIN_COOKIE_NAME, "")
    header_token = request.headers.get("authorization", "").replace("Bearer ", "").strip()
    token = header_token or cookie_token
    return bool(token and token in get_admin_secrets())


def get_current_admin_token(request: Request):
    cookie_token = request.cookies.get(ADMIN_COOKIE_NAME, "")
    header_token = request.headers.get("authorization", "").replace("Bearer ", "").strip()
    token = header_token or cookie_token
    if token and token in get_admin_secrets():
        return token
    return ""


def require_admin_auth(request: Request):
    # 第一道：IP 白名单（若开启）
    require_ip_whitelist(request)
    # 第二道：未配置 ADMIN_PASSWORD 时，后台接口一律拒绝（不再放行）
    if not get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    check_rate_limit(f"admin:{get_client_key(request)}", 120, 60)
    if not is_admin_authorized(request):
        raise HTTPException(status_code=401, detail="Admin authorization required")


async def routing_admin_login_page(request: Request):
    require_ip_whitelist(request)
    check_rate_limit(f"admin-page:{get_client_key(request)}", 60, 60)
    if not get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    if is_admin_authorized(request):
        return RedirectResponse(url=admin_home_path(), status_code=302)
    return templates.TemplateResponse(
        "admin_login.html",
        {
            "request": request,
            "api_prefix": api_prefix,
        },
    )


async def routing_admin_login_submit(request: Request):
    require_ip_whitelist(request)
    client_key = get_client_key(request)
    ensure_login_not_locked(client_key)
    check_rate_limit(f"admin-login:{client_key}", 10, 300)
    if not get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    form = await request.form()
    password = (form.get("password") or "").strip()
    if not password or password not in get_admin_secrets():
        record_failed_login(client_key)
        return templates.TemplateResponse(
            "admin_login.html",
            {
                "request": request,
                "api_prefix": api_prefix,
                "error": "授权码无效",
            },
            status_code=401,
        )

    response = RedirectResponse(
        url=admin_home_path(),
        status_code=302,
    )
    failed_login_buckets.pop(client_key, None)
    # Cookie 安全：HttpOnly 阻止 JS 读取；SameSite=Strict 防 CSRF；
    # Secure 在 HTTPS 下生效（HTTP 反代内网环境 request.url.scheme 为 http，自动不发 Secure）
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    cookie_path = f"/{api_prefix}/admin" if api_prefix else "/admin"
    response.set_cookie(
        ADMIN_COOKIE_NAME,
        value=password,
        httponly=True,
        secure=is_https,
        samesite="strict",
        max_age=ADMIN_COOKIE_MAX_AGE,
        path=cookie_path,
    )
    return response


async def routing_admin_logout(request: Request):
    response = RedirectResponse(url=admin_login_path(), status_code=302)
    cookie_path = f"/{api_prefix}/admin" if api_prefix else "/admin"
    response.delete_cookie(ADMIN_COOKIE_NAME, path=cookie_path)
    return response


async def routing_admin_page(request: Request):
    require_ip_whitelist(request)
    check_rate_limit(f"admin-page:{get_client_key(request)}", 60, 60)
    if not get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    if not is_admin_authorized(request):
        return RedirectResponse(url=admin_login_path(), status_code=302)
    return templates.TemplateResponse(
        "account_proxy_bindings.html",
        {
            "request": request,
            "api_prefix": api_prefix,
        },
    )


async def routing_admin_data(request: Request):
    require_admin_auth(request)
    payload = get_dashboard_payload()
    payload["routing_config"] = get_routing_config()
    payload["proxy_options"] = get_routing_config().get("proxies", [])
    return JSONResponse(payload)


async def routing_admin_save(request: Request):
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    proxies = body.get("proxies", [])
    group_size = body.get("group_size", 25)
    if not isinstance(proxies, list):
        raise HTTPException(status_code=400, detail="proxies must be a list")
    # 允许清空代理池（直连模式）：传 [] 时清理所有 bindings
    if not proxies:
        logger.info("[admin] clearing all proxies (direct mode)")
        empty_config = {
            "proxies": [],
            "groups": [],
            "bindings": {},
            "account_meta": get_routing_config().get("account_meta", {}),
        }
        save_routing_config(empty_config)
        sync_bindings_to_fp({})
    else:
        result = build_group_assignments(list(globals.token_list), proxies, group_size)
        save_routing_config(result)
        sync_bindings_to_fp(result["bindings"])

    # 热同步 antiban 桶：不重启即生效
    try:
        from utils.antiban import bucket as _bucket
        _bucket.resync_from_routing()
    except Exception as e:  # pragma: no cover
        logger.warning(f"[admin] antiban resync failed: {e}")

    audit.record("pool.routing_saved", detail={
        "count": len(proxies), "source": "direct" if not proxies else "proxy_pool",
    })

    return JSONResponse(
        {
            "status": "success",
            "message": "Routing config saved" if proxies else "Proxies cleared (direct mode)",
            "summary": get_dashboard_payload()["summary"],
        }
    )


async def routing_admin_bind_account(request: Request):
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    token = (body.get("token") or "").strip()
    proxy_url = (body.get("proxy_url") or "").strip()
    proxy_name = (body.get("proxy_name") or "").strip()
    if not token or not proxy_url:
        raise HTTPException(status_code=400, detail="token and proxy_url are required")

    config = get_routing_config()
    if not proxy_name:
        proxy = next((item for item in config.get("proxies", []) if item.get("proxy_url") == proxy_url), None)
        proxy_name = proxy.get("name") if proxy else "Custom Proxy"

    binding = update_single_binding(token, proxy_name, proxy_url)
    # 热同步 antiban 桶
    try:
        from utils.antiban import bucket as _bucket
        _bucket.resync_from_routing()
    except Exception as e:
        logger.warning(f"[admin] antiban resync failed: {e}")
    return JSONResponse({"status": "success", "binding": binding})


async def routing_admin_import_accounts(request: Request):
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    text = (body.get("text") or "").strip()
    note = (body.get("note") or "").strip()
    group_name = (body.get("group_name") or "").strip()
    proxy_url = (body.get("proxy_url") or "").strip()
    proxy_name = (body.get("proxy_name") or "").strip()
    overwrite_existing = bool(body.get("overwrite_existing"))
    if not text:
        raise HTTPException(status_code=400, detail="text is required")

    incoming_tokens = []
    for line in text.splitlines():
        token = line.strip()
        if token and not token.startswith("#"):
            incoming_tokens.append(token)

    if not incoming_tokens:
        raise HTTPException(status_code=400, detail="No valid tokens found")

    existing = set(globals.token_list)
    added = []
    updated = []
    for token in incoming_tokens:
        if token not in existing:
            globals.token_list.append(token)
            existing.add(token)
            added.append(token)
        elif overwrite_existing:
            updated.append(token)

    if added:
        globals.persist_token_list()

    config = get_routing_config()
    if proxy_url and not proxy_name:
        proxy = next((item for item in config.get("proxies", []) if item.get("proxy_url") == proxy_url), None)
        proxy_name = proxy.get("name") if proxy else "Custom Proxy"

    for token in added + updated:
        update_account_meta(
            token,
            note=note,
            group_name=group_name or None,
            proxy_name=proxy_name or None,
            proxy_url=proxy_url or None,
        )

    # 审计：只记数量与来源，绝不记 token（account 行本身就是凭据）。
    audit.record("pool.accounts_imported", detail={
        "count": len(added), "outcome": f"updated={len(updated)}",
        "group": group_name or "", "source": "json_body",
    })

    return JSONResponse(
        {
            "status": "success",
            "added_count": len(added),
            "updated_count": len(updated),
            "skipped_count": len(incoming_tokens) - len(added) - len(updated),
            "message": "账号已保存",
        }
    )


async def routing_admin_parse_file(request: Request, file: UploadFile = File(...)):
    """上传文件并解析其中的 token，仅返回预览，不写入。前端确认后再调用 import 路由。"""
    require_admin_auth(request)

    filename = (file.filename or "").strip()
    if not filename:
        raise HTTPException(status_code=400, detail="缺少文件名")

    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_IMPORT_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文件后缀: .{ext}；仅允许 {sorted(ALLOWED_IMPORT_EXTENSIONS)}",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大：最大 {MAX_UPLOAD_BYTES // 1024} KB",
        )

    from utils.token_parser import mask_token, parse_file
    result = parse_file(filename, content)

    # 为前端预览附加 masked 版本，避免整屏泄漏 token
    result["filename"] = filename
    result["masked"] = {
        "refresh_tokens": [mask_token(t) for t in result["refresh_tokens"]],
        "access_tokens": [mask_token(t) for t in result["access_tokens"]],
        "unknown": [mask_token(t) for t in result["unknown"]],
    }
    return JSONResponse(result)


async def routing_admin_delete_account(request: Request):
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    token = (body.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="token is required")

    if token not in globals.token_list:
        raise HTTPException(status_code=404, detail="token not found")

    # 持久化先行：``token_list`` 只是缓存，进程重启时由 ``store.load_all`` 从
    # SQLite 重建。只把 token 从内存里摘掉的话，``accounts`` 行仍是 healthy ——
    # 路由按 ``accounts.status`` 选号，于是账号继续被派发，重启还会把它原样装回
    # 池子。真正让账号下线的操作是把持久状态置为 ``disabled``，这一行留在库里
    # 也把「删了哪个号」的历史与审计保住。
    try:
        durably_disabled = store.set_account_status(token, "disabled")
    except store.StoreError as exc:
        # 写失败时绝不谎报删除：内存原样保留，账号仍是可路由的旧状态。
        logger.error(f"[admin] account removal persistence failed: {exc}")
        raise HTTPException(
            status_code=503,
            detail="账号状态持久化失败，账号未被移除，请重试",
        )

    if not durably_disabled:
        # ``accounts`` 表里本就没有这一行（首启迁移前只存在于 token.txt 的历史
        # 账号）。没有持久状态能把它带回来，下面的内存移除本身就是完整的。
        logger.warning("[admin] account removal had no durable row to disable")

    globals.token_list[:] = [item for item in globals.token_list if item != token]
    remove_account_binding(token)
    if token in globals.refresh_map:
        globals.refresh_map.pop(token, None)
        globals.persist_refresh_map()
    if token in globals.error_token_list:
        globals.error_token_list[:] = [item for item in globals.error_token_list if item != token]
        globals.persist_error_tokens()
    globals.persist_token_list()

    # 审计：删号是不可逆操作，必须留痕。仍不记 token 本身 —— 主体走既有的
    # ``audit.subject_id`` 契约（不可逆派生 id），运营者要定位时对同一个 token
    # 求一次 subject_id 即可比对；「删的是哪一个账号」从而可回答，凭据原文不落库。
    audit.record("pool.account_deleted", subject=audit.subject_id(token), detail={
        "count": 1, "status": "disabled",
    })

    return JSONResponse(
        {
            "status": "success",
            "message": "账号已删除（已停用并移出号池）",
        }
    )


async def routing_admin_refresh_account(request: Request):
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    token = (body.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="token is required")
    if token not in globals.token_list:
        raise HTTPException(status_code=404, detail="token not found")
    if detect_token_type(token) != "RefreshToken":
        raise HTTPException(status_code=400, detail="Only RefreshToken supports manual refresh")

    try:
        access_token = await rt2ac(token, force_refresh=True)
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    refresh_info = globals.refresh_map.get(token, {})
    return JSONResponse(
        {
            "status": "success",
            "message": "RefreshToken 刷新成功",
            "token_masked": f"{access_token[:6]}...{access_token[-4:]}" if access_token else "",
            "refresh_updated_at": refresh_info.get("last_success_at", refresh_info.get("timestamp", 0)),
        }
    )


async def routing_admin_refresh_all_accounts(request: Request):
    require_admin_auth(request)
    refresh_tokens = [token for token in globals.token_list if detect_token_type(token) == "RefreshToken"]
    if not refresh_tokens:
        return JSONResponse(
            {
                "status": "success",
                "message": "当前没有可刷新的 RefreshToken",
                "success_count": 0,
                "failed_count": 0,
            }
        )

    success_count = 0
    failed_tokens = []
    for token in refresh_tokens:
        try:
            await rt2ac(token, force_refresh=True)
            success_count += 1
        except HTTPException:
            failed_tokens.append(token)

    message = f"批量刷新完成：成功 {success_count}，失败 {len(failed_tokens)}"
    return JSONResponse(
        {
            "status": "success" if not failed_tokens else "partial",
            "message": message,
            "success_count": success_count,
            "failed_count": len(failed_tokens),
            "failed_tokens": failed_tokens,
        }
    )


async def routing_admin_test_proxy(request: Request):
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    proxy_url = (body.get("proxy_url") or "").strip()
    if not proxy_url:
        raise HTTPException(status_code=400, detail="proxy_url is required")

    client = Client(proxy=proxy_url, timeout=15)
    results = []
    try:
        targets = [
            "https://chatgpt.com",
            "https://auth0.openai.com",
        ]
        for target in targets:
            try:
                response = await client.get(target, timeout=10)
                results.append({
                    "target": target,
                    "ok": 200 <= response.status_code < 500,
                    "status_code": response.status_code,
                })
            except Exception as exc:
                results.append({
                    "target": target,
                    "ok": False,
                    "error": str(exc),
                })

        overall_ok = all(item.get("ok") for item in results)
        return JSONResponse(
            {
                "status": "success" if overall_ok else "partial",
                "proxy_url": proxy_url,
                "results": results,
            }
        )
    finally:
        await client.close()


async def routing_admin_logs_tail(request: Request):
    """轮询日志：支持增量 since_id、级别、关键字筛选。"""
    require_admin_auth(request)

    from utils.log_buffer import log_buffer

    params = request.query_params
    since_id = params.get("since_id")
    try:
        since_id_val = int(since_id) if since_id not in (None, "") else None
    except ValueError:
        since_id_val = None

    level = (params.get("level") or "").strip().upper() or None
    keyword = (params.get("keyword") or "").strip() or None
    try:
        limit = int(params.get("limit") or 500)
    except ValueError:
        limit = 500
    limit = max(1, min(limit, 2000))

    items = log_buffer.snapshot(
        since_id=since_id_val,
        level=level,
        keyword=keyword,
        limit=limit,
    )
    return JSONResponse(
        {
            "items": items,
            "latest_id": log_buffer.latest_id,
            "capacity": log_buffer.capacity,
            "total": len(log_buffer),
        }
    )


async def routing_admin_logs_download(request: Request):
    """下载日志文本；scope=all 下载全部，否则按筛选下载当前视图。"""
    require_admin_auth(request)

    from utils.log_buffer import log_buffer, render_plaintext

    params = request.query_params
    scope = (params.get("scope") or "filtered").lower()

    if scope == "all":
        records = log_buffer.snapshot_all()
    else:
        level = (params.get("level") or "").strip().upper() or None
        keyword = (params.get("keyword") or "").strip() or None
        records = log_buffer.snapshot(level=level, keyword=keyword, limit=2000)

    text = render_plaintext(records)
    filename = f"chat2api-{int(time.time())}-{scope}.log"
    return PlainTextResponse(
        content=text,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "text/plain; charset=utf-8",
        },
    )


# ============ Harvester 账号元数据 ============

async def routing_admin_harvester_list(request: Request):
    """返回所有 Harvester 账号元数据及统计。"""
    require_admin_auth(request)
    from utils import harvester_meta
    return JSONResponse({
        "accounts": harvester_meta.list_all(),
        "stats": harvester_meta.stats(),
    })


async def routing_admin_harvester_upsert(request: Request):
    """新增或编辑账号元数据（不含密码）。"""
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    email = (body.get("email") or "").strip()
    note = (body.get("note") or "").strip()
    proxy_name = (body.get("proxy_name") or "").strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="email 不合法")

    from utils import harvester_meta
    try:
        rec = harvester_meta.upsert(email, note=note, proxy_name=proxy_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return JSONResponse({"status": "success", "account": rec})


async def routing_admin_harvester_delete(request: Request):
    """删除元数据（不动 token.txt）。"""
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    email = (body.get("email") or "").strip()
    if not email:
        raise HTTPException(status_code=400, detail="email 不能为空")
    from utils import harvester_meta
    ok = harvester_meta.delete(email)
    return JSONResponse({"status": "success" if ok else "not_found"})


async def routing_admin_harvester_bulk_import(request: Request):
    """批量导入 email 清单。接受两种输入：
       1) JSON: {"rows": [{"email":"...","note":"...","proxy_name":"..."}]}
       2) multipart: file= CSV 文件（表头 email,note,proxy_name）
    """
    require_admin_auth(request)
    rows = []
    content_type = request.headers.get("content-type", "")

    if "multipart/form-data" in content_type:
        form = await request.form()
        file = form.get("file")
        if file is None:
            raise HTTPException(status_code=400, detail="缺少 file 字段")
        raw = (await file.read()).decode("utf-8", errors="replace")
        import csv
        import io
        reader = csv.DictReader(io.StringIO(raw))
        for r in reader:
            rows.append({
                "email": (r.get("email") or "").strip(),
                "note": (r.get("note") or "").strip(),
                "proxy_name": (r.get("proxy_name") or "").strip(),
            })
    else:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="需要 JSON 或 CSV 文件")
        rows = body.get("rows") or []
        if not isinstance(rows, list):
            raise HTTPException(status_code=400, detail="rows 必须是数组")

    if not rows:
        raise HTTPException(status_code=400, detail="没有可导入的行")

    from utils import harvester_meta
    result = harvester_meta.bulk_upsert(rows)
    return JSONResponse({"status": "success", **result, "total": len(rows)})


async def routing_admin_harvester_report(request: Request):
    """Harvester 采集成功/失败后回调此接口上报状态。"""
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    email = (body.get("email") or "").strip()
    if not email:
        raise HTTPException(status_code=400, detail="email 不能为空")
    success = bool(body.get("success", True))
    rt_prefix = (body.get("rt_prefix") or "").strip()
    error = (body.get("error") or "").strip()
    imported_token = (body.get("imported_token") or "").strip()

    from utils import harvester_meta
    rec = harvester_meta.report_harvest(
        email=email,
        rt_prefix=rt_prefix,
        success=success,
        error=error,
        imported_token=imported_token,
    )
    return JSONResponse({"status": "success", "account": rec})


# ============ Harvester 浏览器登录（OAuth PKCE，用户在本地浏览器完成）============

async def routing_admin_harvester_authorize_start(request: Request):
    """启动一次 OAuth 授权会话，返回 authorize_url 供前端展示给用户复制。"""
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    email = (body.get("email") or "").strip()
    note = (body.get("note") or "").strip()
    proxy_name = (body.get("proxy_name") or "").strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="email 不合法")

    from utils import oauth_session
    try:
        result = oauth_session.start_session(email, note=note, proxy_name=proxy_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info(f"[harvester-auth] start session for {email}")
    return JSONResponse({"status": "success", **result})


async def routing_admin_harvester_authorize_exchange(request: Request):
    """用户粘贴浏览器地址栏的 com.openai.chat://...?code=X&state=Y 过来。

    步骤：
      1. pop session（验证 session_id 有效且未过期，一次性消费）
      2. 解析 callback URL 拿 code / state
      3. 校验 state 防 CSRF
      4. 用 verifier + code 调 Auth0 /oauth/token 换 refresh_token
      5. 调已有 routing_admin_import_accounts 的内部逻辑写入 chat2api 账号池
      6. 通过 harvester_meta.report_harvest 更新看板
    """
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    session_id = (body.get("session_id") or "").strip()
    callback_url = (body.get("callback_url") or "").strip()
    if not session_id or not callback_url:
        raise HTTPException(status_code=400, detail="session_id 和 callback_url 必填")

    from urllib.parse import parse_qs, urlparse
    from utils import harvester_meta, oauth_session

    sess = oauth_session.pop_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="会话不存在或已过期，请重新开始")

    # 解析回调 URL
    parsed = urlparse(callback_url)
    qs = parse_qs(parsed.query)

    # error 优先
    if qs.get("error"):
        err = qs.get("error", ["unknown"])[0]
        desc = qs.get("error_description", [""])[0]
        harvester_meta.report_harvest(
            email=sess.email, success=False, error=f"{err}: {desc}"[:200]
        )
        raise HTTPException(status_code=400, detail=f"OAuth 错误: {err} {desc}")

    code_list = qs.get("code")
    state_list = qs.get("state")
    if not code_list or not state_list:
        harvester_meta.report_harvest(
            email=sess.email, success=False, error="callback URL 缺 code/state"
        )
        raise HTTPException(status_code=400, detail="回调 URL 中未找到 code 或 state")

    code = code_list[0]
    returned_state = state_list[0]
    if returned_state != sess.state:
        harvester_meta.report_harvest(
            email=sess.email, success=False, error="state mismatch (CSRF?)"
        )
        raise HTTPException(status_code=400, detail="state 不匹配，可能是 CSRF 或会话错配")

    # 换 token
    token_set = await _exchange_code_for_tokens(code, sess)
    rt = token_set.get("refresh_token", "")
    if not rt:
        harvester_meta.report_harvest(
            email=sess.email, success=False, error="Auth0 未返回 refresh_token"
        )
        raise HTTPException(status_code=502, detail="Auth0 响应缺 refresh_token")

    rt_prefix = rt[:12]

    # 复用现有的 import_accounts 业务逻辑：这里为了避免构造假 request，直接调用底层
    try:
        await _harvester_import_rt(sess, rt)
    except Exception as e:
        harvester_meta.report_harvest(
            email=sess.email, success=False, error=f"import failed: {e}"[:200]
        )
        raise HTTPException(status_code=500, detail=f"写入 chat2api 失败: {e}")

    # 更新看板
    harvester_meta.report_harvest(
        email=sess.email,
        rt_prefix=rt_prefix,
        success=True,
        imported_token=rt,
    )
    logger.info(f"[harvester-auth] ✓ {sess.email} → rt_prefix={rt_prefix[:8]}...")
    return JSONResponse({
        "status": "success",
        "email": sess.email,
        "rt_prefix": rt_prefix,
    })


async def routing_admin_harvester_import_cookie(request: Request):
    """从浏览器粘贴的 NextAuth session cookie 导入账号。

    支持 3 种粘贴格式（自动识别）：
      1. 单一 cookie value:           "eyJxxxxx..."
      2. 完整 cookie 串（多片）:      "__Secure-next-auth.session-token.0=xxx; __Secure-next-auth.session-token.1=yyy"
      3. 完整 document.cookie 字符串: "_ga=xxx; __Secure-next-auth.session-token.0=xxx; __Secure-next-auth.session-token.1=yyy; cf_clearance=xxx"

    自动提取 `__Secure-next-auth.session-token.N` 的所有片段，按顺序拼接。

    前端传递 {email, session_token, note?, proxy_name?}。
    """
    require_admin_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    email = (body.get("email") or "").strip()
    raw_input = (body.get("session_token") or "").strip()
    note = (body.get("note") or "").strip()
    proxy_name = (body.get("proxy_name") or "").strip()

    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="email 不合法")
    if not raw_input:
        raise HTTPException(status_code=400, detail="session_token 不能为空")

    # ----- 智能解析分片 cookie -----
    from chatgpt.refreshToken import SESS_CHUNK_SEPARATOR, sess2ac
    session_cookie = _parse_session_cookie_input(raw_input)
    if not session_cookie or len(session_cookie) < 20:
        raise HTTPException(
            status_code=400,
            detail="未识别到有效的 session-token cookie。"
                   "请从浏览器 F12 → Application → Cookies 复制整段 Cookie 字符串粘贴。",
        )

    storage_key = "sess-" + session_cookie
    chunk_count = session_cookie.count(SESS_CHUNK_SEPARATOR) + 1 if SESS_CHUNK_SEPARATOR in session_cookie else 1
    logger.info(
        f"[harvester-cookie] parsed {chunk_count} chunk(s) for {email}"
    )

    # 验证 cookie 是否真能换出 access_token
    from utils import harvester_meta
    from utils.routing import get_routing_config, update_account_meta

    try:
        access_token = await sess2ac(storage_key, force_refresh=True)
    except Exception as e:
        harvester_meta.report_harvest(
            email=email, success=False, error=f"cookie 验证失败: {e}"
        )
        raise HTTPException(status_code=400, detail=f"Cookie 验证失败：{str(e)[:200]}")

    if not access_token:
        raise HTTPException(status_code=400, detail="Cookie 有效但未拿到 access_token")

    # 写入 token 池
    if storage_key not in globals.token_list:
        globals.token_list.append(storage_key)
        globals.persist_token_list()

    # 绑定代理 / 备注
    proxy_url = ""
    if proxy_name:
        cfg = get_routing_config()
        match = next(
            (p for p in cfg.get("proxies", []) if p.get("name") == proxy_name),
            None,
        )
        if match:
            proxy_url = match.get("proxy_url", "") or ""
        else:
            logger.warning(
                f"[harvester-cookie] proxy_name='{proxy_name}' 未找到"
            )
    final_note = f"{email} [chunks={chunk_count}]" + (f" · {note}" if note else "")
    update_account_meta(
        storage_key,
        note=final_note,
        group_name=None,
        proxy_name=proxy_name if proxy_url else None,
        proxy_url=proxy_url if proxy_url else None,
    )

    # 更新看板
    harvester_meta.report_harvest(
        email=email,
        rt_prefix=f"sess({chunk_count})...",
        success=True,
        imported_token=storage_key,
    )

    logger.info(f"[harvester-cookie] ✓ {email} → chunks={chunk_count}, access_token 已换出")
    return JSONResponse({
        "status": "success",
        "email": email,
        "token_type": "SessionToken",
        "chunks": chunk_count,
        "access_token_preview": access_token[:16] + "...",
    })


def _parse_session_cookie_input(raw: str) -> str:
    """从用户粘贴的原始输入中提取 NextAuth session-token，按分片顺序拼接。

    支持 5 种粘贴姿势：
      1. 整段 document.cookie      "_ga=x; __Secure-next-auth.session-token.0=v0; __Secure-next-auth.session-token.1=v1; ..."
      2. 只带 session 的 cookie 串 "__Secure-next-auth.session-token.0=v0; __Secure-next-auth.session-token.1=v1"
      3. 单片（老版）               "__Secure-next-auth.session-token=value"
      4. 裸 value 分号拼接（F12 Application 逐个复制后拼）  "value0;value1"
      5. 单个裸 value（未分片时）   "eyJxxx.yyy.zzz..."

    返回内部存储用的字符串：
      - 单片：cookie 原值
      - 多片：chunk0|||chunk1|||chunk2...
    """
    import re
    from chatgpt.refreshToken import SESS_CHUNK_SEPARATOR

    txt = raw.strip()
    # 去掉 "Cookie:" 前缀
    if txt.lower().startswith("cookie:"):
        txt = txt[7:].strip()

    # 归一化全角标点（用户可能用输入法不小心敲成全角）
    txt = txt.translate(str.maketrans({
        "\uff1b": ";",   # ； 全角分号
        "\uff1d": "=",   # ＝ 全角等号
        "\u3000": " ",   # 　 全角空格
        "\uff1a": ":",   # ： 全角冒号
    }))

    # 情况 1：整段只是一个裸值（无 ; 无 =）
    if "=" not in txt and ";" not in txt:
        return txt

    indexed_chunks = {}       # {.N 下标: value}（带 name.N）
    single_match = None        # 带 name 的单片
    positional_chunks = []     # 没 name 的裸 value（按顺序收集）

    for part in re.split(r";\s*", txt):
        part = part.strip()
        if not part:
            continue

        if "=" not in part:
            # 没 name 的裸 value：只接受看起来像 JWE/base64url 的长片段
            # 避免把 cookie 噪音碎片误吞
            if len(part) >= 50 and re.match(r"^[A-Za-z0-9_\-\.=+/]+$", part):
                positional_chunks.append(part)
            continue

        key, _, value = part.partition("=")
        key = key.strip()
        value = value.strip()
        # 带下标的 __Secure-next-auth.session-token.N
        m = re.match(r"^__Secure-next-auth\.session-token\.(\d+)$", key)
        if m:
            indexed_chunks[int(m.group(1))] = value
            continue
        # 不带下标的单片（老版或非分片情况）
        if key in ("__Secure-next-auth.session-token",
                   "__Host-next-auth.session-token",
                   "next-auth.session-token"):
            single_match = value

    # 优先级：带 name 的下标 chunk > 带 name 的单片 > 裸 value 顺序拼接 > 整段兜底

    if indexed_chunks:
        ordered = [indexed_chunks[i] for i in sorted(indexed_chunks.keys())]
        if len(ordered) == 1:
            return ordered[0]
        return SESS_CHUNK_SEPARATOR.join(ordered)

    if single_match:
        return single_match

    # 姿势 4：裸 value 用分号拼接的情况
    if positional_chunks:
        if len(positional_chunks) == 1:
            return positional_chunks[0]
        return SESS_CHUNK_SEPARATOR.join(positional_chunks)

    # 兜底：整段看起来是合法 JWE（长，字符集对）
    if len(txt) >= 100 and re.match(r"^[A-Za-z0-9_\-\.=+/]+$", txt):
        return txt

    return ""


async def _exchange_code_for_tokens(code: str, sess) -> dict:
    """调用 OpenAI /oauth/token 换 refresh_token。

    使用 Codex CLI 风格：application/x-www-form-urlencoded。
    端点从 oauth_session._get_oauth_config() 取（auth.openai.com/oauth/token）。
    """
    from urllib.parse import urlencode
    from utils.Client import Client
    from utils import oauth_session as _oauth

    client_id, redirect_uri, _audience, _scope, _auth_url, token_url = _oauth._get_oauth_config()
    form = urlencode({
        "grant_type": "authorization_code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code": code,
        "code_verifier": sess.verifier,
    })
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Codex_CLI/0.1.0",
    }

    c = Client(impersonate=None)
    try:
        # curl_cffi 的 post 接受 data= 作为 form body
        r = await c.post(token_url, data=form, headers=headers, timeout=20)
        raw = (r.text or "").strip()
        if r.status_code != 200:
            raise RuntimeError(f"OpenAI token status={r.status_code} body={raw[:300]}")
        import json as _json
        payload = _json.loads(raw)
        if "refresh_token" not in payload:
            raise RuntimeError(f"响应缺 refresh_token: keys={list(payload.keys())}")
        return payload
    finally:
        await c.close()


async def _harvester_import_rt(sess, refresh_token: str) -> None:
    """把 rt 写入 chat2api 账号池（复用现有 import 流程的底层调用）。"""
    from utils.routing import (
        get_routing_config,
        update_account_meta,
    )
    # 加到 globals.token_list + token.txt
    if refresh_token not in globals.token_list:
        globals.token_list.append(refresh_token)
        globals.persist_token_list()

    # 绑定代理 / 备注
    proxy_url = ""
    proxy_name = sess.proxy_name or ""
    if proxy_name:
        cfg = get_routing_config()
        match = next(
            (p for p in cfg.get("proxies", []) if p.get("name") == proxy_name),
            None,
        )
        if match:
            proxy_url = match.get("proxy_url", "") or ""
        else:
            logger.warning(
                f"[harvester-auth] proxy_name='{proxy_name}' 未找到，rt 已导入但不绑定代理"
            )
    note = f"{sess.email}" + (f" · {sess.note}" if sess.note else "")
    update_account_meta(
        refresh_token,
        note=note,
        group_name=None,
        proxy_name=proxy_name if proxy_url else None,
        proxy_url=proxy_url if proxy_url else None,
    )


# ------------------------------------------------------------------ SaaS 用户管理

# 运营者可切换的用户状态。``banned`` 走的是与「改密踢下线」同一条会话吊销路径
# （``gateway.user.revoke_user_sessions`` → ``store.bump_pw_version``），不新增会话表。
_USER_STATUSES = ("active", "banned")


def _mask_email(email: str) -> str:
    """列表展示用的脱敏邮箱：``ab***@example.com``。"""
    email = email or ""
    local, _, domain = email.partition("@")
    if not domain:
        return "***"
    return f"{local[:2]}***@{domain}"


# 扫描的审计条数上限：分配失败是低频事件，500 条足够覆盖运营台一屏用户。
# 读一次、按 subject 建索引，避免每个用户各扫一遍审计库。
_FAILURE_AUDIT_SCAN = 500

# 分配失败 → 最近一次原因。与 ``gateway.saas._ALLOCATION_MESSAGES`` 是同一套匿名
# 代码，但这里保留**代码**而不是翻译成文案：运营者要对日志和告警，不是给用户看。
_ALLOCATION_FAILURE_ACTION = "payment.awaiting_allocation"


def _recent_allocation_failures(limit: int = _FAILURE_AUDIT_SCAN) -> dict:
    """``{subject: {"reason", "at"}}`` —— 每个用户最近一次账号分配失败。

    分配失败**不落库**（见 ``gateway.saas._fulfil_order``：不为它新增列），但每次
    失败都会写一条 ``payment.awaiting_allocation`` 审计。运营者问「这个人付了钱
    为什么还不能用」，那条记录就是唯一且权威的答案 —— 所以这里读审计，而不是
    再造一份状态。新在前，第一次出现即为最近一次。
    """
    failures = {}
    for event in audit.recent(limit):
        if event.get("action") != _ALLOCATION_FAILURE_ACTION:
            continue
        subject = event.get("subject") or ""
        if subject and subject not in failures:
            failures[subject] = {
                "reason": (event.get("detail") or {}).get("reason") or "",
                "at": event.get("at"),
            }
    return failures


def _operator_lifecycle(email: str, seed: str) -> dict:
    """运营者视图里的生命周期事实：试用 / 到期 / 冻结 / 续费。

    全部从既有真相源现算（``trial_grants`` / ``orders`` / ``users``），不新增列、
    不缓存、不新增第二份状态：运营台看到的状态与用户实际享受的权益必须是同一套
    判据推导出来的，否则它迟早会与准入裁决漂移。

    读取一律 ``strict=True``：查不到和「没有」在这里是两件事，把数据库故障显示成
    「无试用 / 未付费」会让运营者据此做出错误的处置。失败时 ``lifecycle_ok=False``，
    其余字段留空 —— 页面上就是「未知」，而不是「零」。

    刻意**不**返回任何凭据：seed、号池账号 token、密码哈希一个都不进这个结构。
    """
    now = int(time.time())
    trial = trials.trial_state(email, strict=True)
    block_reason = trials.trial_blocked_reason(email, strict=True)

    orders = store.list_orders(email=email, strict=True)
    paid = [o for o in orders if (o.get("status") or "") == "paid"]
    active = entitlements.active_orders(email, now)
    expiries = [int(o.get("expires_at") or 0) for o in paid if o.get("expires_at")]
    last_expires = max(expiries) if expiries else None
    current = active[0] if active else None

    row = store.get_user(seed) if seed else None
    return {
        "lifecycle_ok": True,
        "trial": {
            "granted": trial["granted"],
            "tier": trial["tier"],
            "total": trial["total"],
            "used": trial["used"],
            "reserved": trial["reserved"],
            "remaining": trial["remaining"],
            "exhausted": bool(trial["granted"] and trial["admission_balance"] <= 0),
            # 不能用试用的真实原因（"" = 可以用；"paid_active" = 当前付费，不算异常）
            "block_reason": block_reason,
        },
        "subscription": {
            "active": bool(current),
            "tier": (current or {}).get("_tier") or "",
            "expires_at": (current or {}).get("_expires") or last_expires,
            "expires_on": _fmt_ts((current or {}).get("_expires") or last_expires),
            "days_left": max(0, ((current or {}).get("_expires", 0) - now + 86399) // 86400)
            if current else 0,
        },
        "seed": {
            "status": (row or {}).get("status") or "",
            "plan_type": (row or {}).get("plan_type") or "",
            # frozen 是 Seed 绑定的到期状态，与 user_auth.status 是两件事：
            # 冻结的是绑定，不是账号 —— 用户仍然必须能登录并续费。
            "frozen": ((row or {}).get("status") or "") == "frozen",
            "bound": bool((row or {}).get("current_account")),
        },
        "renewal": {
            "paid_orders": len(paid),
            "last_expires_at": last_expires,
            "last_expires_on": _fmt_ts(last_expires),
            # 到期且当前无有效订单 = 需要续费（这是「到期冻结」的运营侧信号）
            "renewal_due": bool(paid) and not active,
        },
    }


def _fmt_ts(ts) -> str:
    """时间戳 → ``YYYY-MM-DD``；空值返回空串（不返回 "None" 或 1970）。"""
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return ""
    return time.strftime("%Y-%m-%d", time.localtime(ts))


async def routing_admin_users(request: Request):
    """已注册用户列表（脱敏邮箱 + 状态 + 档次 + 生命周期），供封禁与排障定位对象。

    只回可操作的运营字段：**不含**密码哈希、seed、号池账号 token、会话 token。
    生命周期部分见 :func:`_operator_lifecycle`。
    """
    require_admin_auth(request)
    failures = _recent_allocation_failures()
    rows = []
    for row in store.list_user_auth():
        email = row.get("email") or ""
        subject = audit.subject_id(email)
        entry = {
            "email": _mask_email(email),
            "subject": subject,
            "status": row.get("status") or "active",
            "tier_id": row.get("tier_id") or "",
            # 分配失败原因取自审计（见 _recent_allocation_failures），与生命周期
            # 的存储读分开：审计库不可用时不该把整张用户表一起打成未知。
            "failure": failures.get(subject) or {"reason": "", "at": None},
        }
        try:
            entry.update(_operator_lifecycle(email, row.get("seed") or ""))
        except store.StoreError:
            # 单个用户的账面读不出来时，如实标为未知，而不是回一份零值让他
            # 看起来「没买过、没试用」。列表的其余部分照常给出。
            logger.error("[admin] user lifecycle unavailable")
            entry["lifecycle_ok"] = False
        rows.append(entry)
    return JSONResponse({"status": "success", "users": rows})


async def routing_admin_user_status(request: Request):
    """封禁 / 解封一个 SaaS 用户，并吊销其在所有设备上的 web 会话。

    顺序是刻意的：先落库状态，再吊销会话。反过来会出现「会话已经踢掉、状态却没写进去」
    的窗口 —— 用户可以立刻用密码重新登录回来，而运营者看到的是「封禁失败」。
    现在的失败模式更安全：状态已 banned，即便吊销失败，``_current_email`` 的状态检查
    仍然会挡住旧 cookie（那道检查不依赖 pw_version）。
    """
    require_admin_auth(request)
    is_form = request.headers.get("content-type", "").split(";", 1)[0] in (
        "application/x-www-form-urlencoded", "multipart/form-data")
    if is_form:
        from utils import user_csrf
        body = await request.form()
        user_csrf.verify(request, body.get("csrf_token") or "")
        subject = str(body.get("subject") or "")
        email = next((row["email"] for row in store.list_user_auth()
                      if subject and audit.subject_id(row.get("email") or "") == subject), "")
        if not email:
            raise HTTPException(status_code=404, detail="user not found")
    else:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body")
        email = (body.get("email") or "").strip().lower()
    status = (body.get("status") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="email is required")
    if status not in _USER_STATUSES:
        raise HTTPException(status_code=400, detail="unsupported status")

    if not store.get_user_auth(email):
        raise HTTPException(status_code=404, detail="user not found")

    subject = audit.subject_id(email)
    try:
        store.upsert_user_auth(email, status=status, strict=True)
    except store.StoreError:
        audit.record("user.status_changed", ok=False, subject=subject,
                     detail={"status": status, "reason": "store_error"})
        raise HTTPException(status_code=503, detail="用户状态未能保存")

    revoked = 0
    if status == "banned":
        # 惰性导入：``gateway.user`` 只在 ENABLE_GATEWAY 时随 app 一起注册，
        # 而本模块总是被导入。放在这里既不动全局导入顺序，也让测试能替换它。
        from gateway.user import revoke_user_sessions
        try:
            revoked = revoke_user_sessions(email)
        except store.StoreError:
            # 状态已经生效；如实报告吊销未完成，让运营者知道还有旧 cookie 没被踢掉。
            audit.record("user.status_changed", ok=False, subject=subject,
                         detail={"status": status, "reason": "session_revocation_failed"})
            raise HTTPException(status_code=503, detail="用户已封禁，但会话吊销未完成")

    audit.record("user.status_changed", subject=subject, detail={
        "status": status, "result": f"pw_version={revoked}", "source": "admin_api",
    })
    if is_form:
        root = f"/{api_prefix}/admin/users" if api_prefix else "/admin/users"
        return RedirectResponse(url=f"{root}?user={subject}", status_code=303)
    return JSONResponse({
        "status": "success",
        "subject": subject,
        "user_status": status,
        "sessions_revoked": revoked,
    })


async def routing_admin_audit(request: Request, limit: int = 100):
    """最近的运营审计记录（号池 / 支付 / 用户）。不含任何凭据与邮箱原文。"""
    require_admin_auth(request)
    return JSONResponse({"status": "success", "events": audit.recent(limit)})


async def routing_admin_logs_page(request: Request):
    """日志 HTML（W6-L）。JSON tail 仍在 /admin/logs/tail。"""
    from gateway import admin_ops
    redirect = admin_ops._page_gate(request)
    if redirect is not None:
        return redirect
    return templates.TemplateResponse(
        "admin_logs.html",
        {"request": request, "api_prefix": api_prefix, "nav_active": "logs"},
        headers={"Cache-Control": "no-store"},
    )


async def routing_admin_audit_page(request: Request, limit: int = 100):
    """审计 HTML（W6-L）。JSON 列表让位到 /admin/api/audit。"""
    from gateway import admin_ops
    redirect = admin_ops._page_gate(request)
    if redirect is not None:
        return redirect
    events = []
    for event in audit.recent(limit):
        detail = event.get("detail") or {}
        events.append({
            **event,
            "at_on": _fmt_ts(event.get("at")),
            "source": detail.get("source", ""),
            "reason": detail.get("reason", ""),
            "result": detail.get("result", ""),
        })
    return templates.TemplateResponse(
        "admin_audit.html",
        {"request": request, "api_prefix": api_prefix, "nav_active": "audit",
         "events": events},
        headers={"Cache-Control": "no-store"},
    )


async def routing_admin_antiban_metrics(request: Request):
    """antiban 匿名指标快照。

    metrics_snapshot() 只返回计数与有界枚举，不含 token、bucket id、代理串或
    上游原文，因此可以直接暴露；但「可暴露」不等于「可公开」——它仍然读得到
    部署形态与死号存量，所以和其它后台接口一样走 require_admin_auth。

    antiban 关闭时快照是零值 + enabled=false，不是 404：路由存在本身就是
    「开关关掉了」和「这个版本没有这个接口」的区分点。
    """
    require_admin_auth(request)
    from utils.antiban import metrics_snapshot

    return JSONResponse(metrics_snapshot())


# --------------------------------------------------------------- 订单 / 支付运营
#
# 这一块解决的是「出了问题只能翻日志、连数据库」：订单列表（可筛选）、订单详情、
# 手工补单、权益处理入口、异常标记。它**不新增任何真相源**：
#   - 订单状态只来自 ``orders`` 表；
#   - 异常标记是审计记录（谁在什么时候标的，就在同一条记录里），不落新列；
#   - 旧退款入口只提示迁移，须在权益处理页预览并确认具体权益。

_ORDER_STATUS_LABELS = {
    "pending": "待支付", "paid": "已支付", "failed": "失败", "expired": "已过期",
    "refunding": "退款处理中", "refunded": "已退款",
}

# 异常标记的原因码是**固定枚举**，不接受自由文本：审计记录里不放运营者手打的内容，
# 只放一个可检索的代码（自由文本会漂移成事实上的第二份备注系统）。
_ORDER_FLAG_CODES = ("amount_mismatch", "payment_lost", "account_issue",
                     "user_dispute", "other")
_ORDER_FLAG_ACTION = "payment.order_flagged"
_ORDER_AUDIT_SCAN = 500
# 订单列表的扫描窗口（新在前）。订单表只增不减，管理台没有理由全表读进内存。
_ORDER_SCAN_LIMIT = 2000


def _as_ts(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _order_flags(limit: int = _ORDER_AUDIT_SCAN) -> dict:
    """``{order_id: {"code", "at"}}`` —— 每张单**最近一次**人工异常标记。

    标记不落到 ``orders`` 表：为它加列等于给运营备注开一个没有历史的状态字段，而
    「谁在什么时候标了它」才是运营者真正要问的。审计里第一条（新在前）即为最近一次。
    """
    flags = {}
    for event in audit.recent(limit):
        if event.get("action") != _ORDER_FLAG_ACTION:
            continue
        detail = event.get("detail") or {}
        order_id = detail.get("order_id") or ""
        if order_id and order_id not in flags:
            flags[order_id] = {"code": detail.get("reason") or "", "at": event.get("at")}
    return flags


def _order_view(order: dict, flags: dict) -> dict:
    """订单 → 运营台行。邮箱脱敏、不含 seed / token / 渠道凭据。"""
    status = (order.get("status") or "").lower()
    created = _as_ts(order.get("created_at"))
    expires = _as_ts(order.get("expires_at"))
    plan_id = order.get("tier_id") or ""
    plan = plans.plan_detail(plan_id)
    flag = flags.get(order.get("order_id") or "")
    return {
        "order_id": order.get("order_id") or "",
        "email": _mask_email(order.get("email") or ""),
        "plan_id": plan_id,
        "plan_label": plans.plan_short_label(plan_id) if plan else (plan_id or "—"),
        "billing_cycle": plan.get("duration") if plan else "",
        "billing_cycle_label": plan.get("label") if plan else "",
        "billing_days": plan.get("days") if plan else None,
        "unit_price": plan.get("price") if plan else None,
        "amount": order.get("amount") or "",
        "currency": order.get("currency") or "",
        "provider": order.get("payment_provider") or "",
        "method": order.get("payment_method") or "",
        "status": status,
        "status_label": _ORDER_STATUS_LABELS.get(status, status or "—"),
        "created_at": created, "created_on": _fmt_ts(created),
        "expires_at": expires, "expires_on": _fmt_ts(expires),
        "flag": flag or None,
    }


def _order_audit_trail(order_id: str) -> list:
    """与该订单相关的审计记录（新在前）。只按 order_id 匹配，不按用户。"""
    trail = []
    for event in audit.recent(_ORDER_AUDIT_SCAN):
        if (event.get("detail") or {}).get("order_id") != order_id:
            continue
        trail.append({"at": event.get("at"), "at_on": _fmt_ts(event.get("at")),
                      "action": event.get("action"), "actor": event.get("actor"),
                      "ok": bool(event.get("ok")), "detail": event.get("detail") or {}})
    return trail


def _read_order_or_404(order_id: str) -> dict:
    try:
        order = store.get_order(order_id, strict=True)
    except store.StoreError:
        # 查不到与读不了是两件事：数据库故障时不能报「订单不存在」。
        raise HTTPException(status_code=503, detail="订单库暂不可用")
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    return order


def _json_body(raw) -> dict:
    return raw if isinstance(raw, dict) else {}


async def _safe_json(request: Request):
    """请求体 → dict；不是 JSON（或空体）时退化成空 dict，由各入口自己判必填字段。"""
    try:
        return await request.json()
    except Exception:
        return {}


async def routing_admin_orders_page(request: Request):
    require_ip_whitelist(request)
    check_rate_limit(f"admin-page:{get_client_key(request)}", 60, 60)
    if not get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    if not is_admin_authorized(request):
        return RedirectResponse(url=admin_login_path(), status_code=302)
    return templates.TemplateResponse(
        "admin_orders.html",
        {"request": request, "api_prefix": api_prefix},
    )


async def routing_admin_orders_data(request: Request, status: str = "", q: str = "",
                                    limit: int = 200):
    """订单列表（可按状态与关键字筛选）。金额与状态原样来自订单表，不做事后推算。

    扫描窗口固定有界（``_ORDER_SCAN_LIMIT``，新在前）：订单表只增不减，管理台没有
    理由把整张表读进内存。因此 ``total`` 是**窗口内**的匹配数，``scan_limit`` 一并
    返回，让调用方知道这个数字的边界。
    """
    require_admin_auth(request)
    try:
        orders = store.list_orders(strict=True, limit=_ORDER_SCAN_LIMIT)
    except store.StoreError:
        raise HTTPException(status_code=503, detail="订单库暂不可用")
    status = (status or "").strip().lower()
    from utils.onboarding_commerce import order_matches_keyword
    flags = _order_flags()
    rows = []
    for order in orders:
        if status and (order.get("status") or "").lower() != status:
            continue
        if not order_matches_keyword(order, q or ""):
            continue
        rows.append(_order_view(order, flags))
    total = len(rows)
    return JSONResponse({"status": "success", "total": total, "scan_limit": _ORDER_SCAN_LIMIT,
                         "orders": rows[:max(1, min(int(limit or 200), 500))],
                         "flag_codes": list(_ORDER_FLAG_CODES)})


async def routing_admin_order_detail(request: Request, order_id: str = ""):
    """订单详情：订单本体 + 当前权益判断 + 该单的完整审计链。"""
    require_admin_auth(request)
    order = _read_order_or_404((order_id or "").strip())
    email = order.get("email") or ""
    view = _order_view(order, _order_flags())
    try:
        active = [o.get("order_id") for o in entitlements.active_orders(email)]
    except store.StoreError:
        active = None
    stored = payment.settled_transaction(order.get("order_id") or "")
    view.update({
        "audit_trail": _order_audit_trail(order.get("order_id") or ""),
        # 这张单此刻是否真的在支撑权益（同 email 的其它有效订单也会计入）
        "entitlement_active": None if active is None else view["order_id"] in active,
        "tier_now": entitlements.effective_tier_for_email(email) if email else "",
        # 渠道流水号只回显渠道与是否存在，不回显流水号本身
        "channel_transaction_known": bool(stored),
        "refundable": (order.get("status") or "").lower() == "paid",
        "fulfillable": (order.get("status") or "").lower() == "pending",
    })
    return JSONResponse({"status": "success", "order": view})


async def routing_admin_order_refund(request: Request):
    """Reject legacy refunds and direct operators to an explicit entitlement preview."""
    require_admin_auth(request)
    payload = _json_body(await _safe_json(request))
    order_id = str(payload.get("order_id") or "").strip()
    if not order_id:
        raise HTTPException(status_code=400, detail="缺少订单号")
    from utils import user_csrf
    csrf_token = payload.get("csrf_token")
    user_csrf.verify(request, csrf_token if isinstance(csrf_token, str) else "")
    order = _read_order_or_404(order_id)
    audit.record("payment.refund_rejected", actor="admin", ok=False,
                 subject=audit.subject_id(order.get("email") or ""),
                 detail={"order_id": order_id, "reason": "explicit_entitlement_required",
                         "source": "admin"})
    root = ("/" + api_prefix if api_prefix else "") + "/admin/entitlement-ops"
    target = root + "?" + urlencode({"query": order_id})
    raise HTTPException(status_code=409,
                        detail=f"请前往 {target}，选择具体权益后预览并确认操作。")


async def routing_admin_order_fulfil(request: Request):
    """手工补单：运营者独立确认收款后，把一张 pending 单落到权益上。

    必须显式 ``confirm: true``；审计会把它记成 ``source=manual``，与渠道结算
    （``source=reconcile`` / ``provider_callback``）永远分得开。
    """
    require_admin_auth(request)
    payload = _json_body(await _safe_json(request))
    order_id = str(payload.get("order_id") or "").strip()
    if not order_id:
        raise HTTPException(status_code=400, detail="缺少订单号")
    try:
        result = await run_in_threadpool(
            payment_reconcile.manual_fulfil, order_id,
            operator_confirmed=payload.get("confirm") is True, actor="admin")
    except store.StoreError:
        raise HTTPException(status_code=503, detail="订单库暂不可用")
    return JSONResponse({"status": "success", "result": result})


async def routing_admin_order_flag(request: Request):
    """异常标记：给一张单挂一个可检索的原因码（不改订单状态，不碰权益）。"""
    require_admin_auth(request)
    payload = _json_body(await _safe_json(request))
    order_id = str(payload.get("order_id") or "").strip()
    code = str(payload.get("code") or "").strip()
    if not order_id:
        raise HTTPException(status_code=400, detail="缺少订单号")
    if code not in _ORDER_FLAG_CODES:
        raise HTTPException(status_code=400, detail="未知的标记原因")
    order = _read_order_or_404(order_id)
    audit.record(_ORDER_FLAG_ACTION, actor="admin", subject=audit.subject_id(order.get("email") or ""),
                 detail={"order_id": order_id, "reason": code,
                         "status": order.get("status") or "", "source": "admin"})
    return JSONResponse({"status": "success", "flag": {"code": code}})


async def routing_admin_order_reconcile(request: Request):
    """手工触发一轮对账（定时任务之外的兜底入口）。

    扫描是同步的、且会对渠道发 HTTP，因此丢到线程池里跑，不能阻塞事件循环。
    """
    require_admin_auth(request)
    summary = await run_in_threadpool(payment_reconcile.reconcile_pending_orders)
    return JSONResponse({"status": "success", "summary": summary})


# --------------------------------------------------------------- 系统总览（§4.1）
#
# 运营者打开的第一页，30 秒内判断系统是否正常。这一块**不新增任何真相源**：
#
#   账号 ← utils.antiban.circuit.snapshot_all_circuit_states()（§7 的账号快照）
#   节点 ← utils.proxy_health.snapshot_all_nodes()（§7 的节点快照）
#   席位 ← utils.seed_lifecycle.snapshot_seat_occupancy()（§7 的席位快照）
#   请求 ← utils.antiban.guard.get_admission_observability()（准入分母与拒绝计数）
#   事件流 ← utils.log_buffer 里算法层自己写的匿名行（见 _EVENT_PATTERNS）
#
# 三条纪律，与 ``INTERFACE_DESIGN.md`` §4.1 / §7 一一对应：
#
# 1. **取不到就说不可用**。每个来源都是 try/except 包裹的：读失败时该组计数返回
#    ``available=False`` 与原因，页面写「不可用」。面板上一个编造的 0 会被读成
#    「一切正常」，那比空白危险得多。
# 2. **只出现不可逆摘要**。账号以 ``anon:`` 摘要出现，节点以登记处已经脱敏的
#    ``node-`` 摘要出现；token、代理 URL、代理凭据、上游原文一律不进响应。
#    事件流只按**严格形状**解析日志并把捕获到的字段重新拼进固定文案，
#    不搬运原文 —— 原文里可能出现任何东西，包括凭据。
# 3. **一次请求只采样一次**。准入计数是进程内累加值，「近 5 分钟」由一个采样环
#    的两次读数之差得出；同一请求里重复采样会把窗口压成 0 秒，比率随即失真。

# §6.2 的数据契约 ``?window=5min``。窗口集合固定，未知取值直接 400。
METRICS_WINDOWS = {"5min": 300, "15min": 900, "1h": 3600}
METRICS_WINDOW_S = METRICS_WINDOWS["5min"]
# 事件流的条数上限：契约默认 20 条，页面一次最多读这么多行日志。
MAX_EVENT_LIMIT = 200
_EVENT_SCAN_LIMIT = 500

# 采样环。保留一个「窗口开始之前」的基线点，窗口口径才有分母；上限只是防御
# （正常 prune 已经按时间收敛，这条防的是 5 分钟内被刷出几万个采样点）。
_OVERVIEW_SAMPLE_MAX = 120
_overview_samples = deque()
_overview_lock = threading.Lock()

# 事件流只认这些形状。每条的捕获组都是**有界取值**：匿名摘要（anon:/node-）、
# 枚举原因、状态码、计数。表外的日志行一律丢弃，包括看起来像事件的行。
_EVENT_PATTERNS = (
    (re.compile(r"\[antiban\] circuit OPEN (anon:[0-9a-f]+) reason=([a-z_]+)"),
     "circuit_open", "账号 {0} 熔断（{1}）"),
    (re.compile(r"\[antiban\] (anon:[0-9a-f]+) marked dead: reason=([a-z_]+)"),
     "account_dead", "账号 {0} 标记死号（{1}）"),
    (re.compile(r"\[antiban\] admission denied: ([a-z_]+) \[([a-z_]+)\] -> (\d{3}) "
                r"\((anon:[0-9a-f]+)\)"),
     "denial", "拒绝 · {0}（{1}）→ {2} · {3}"),
    (re.compile(r"\[proxy\]\[node\] (node-[a-z0-9]+) degraded: (\d+) consecutive probe "
                r"failures"),
     "node_degraded", "节点 {0} 降级（连续 {1} 次探测失败）"),
    (re.compile(r"\[proxy\]\[node\] (node-[a-z0-9]+) unusable after (\d+)s degraded; "
                r"evacuated (\d+) account"),
     "node_unusable", "节点 {0} 不可用（降级 {1}s），已迁出 {2} 个账号"),
    (re.compile(r"\[proxy\]\[migrate\] sweep: migrated=(\d+) candidates=(\d+)"),
     "migration", "账号迁移：本轮迁徙 {0} 个 / 候选 {1} 个"),
    (re.compile(r"\[proxy\]\[migrate\] evacuation of (node-[a-z0-9]+): moved (\d+)/(\d+) "
                r"account"),
     "evacuation", "节点 {0} 迁出账号 {1}/{2}"),
)


def reset_request_samples():
    """清空请求采样环（测试与显式复位用）。"""
    with _overview_lock:
        _overview_samples.clear()


def _unavailable(reason, **fields):
    """一组计数的「不可用」形状：键集合与可用时一致，值为 None。

    键集合不随可用性变化，消费方（页面、接口、W6 后续页面）不需要两套解析。
    """
    return {"available": False, "reason": reason, **fields}


def _read_admission():
    """本次的准入读数（分母、拒绝数、按原因/类别的分布）。"""
    from utils.antiban import guard

    active = bool(getattr(configs, "enable_antiban", False))
    try:
        return dict(guard.get_admission_observability(active=active) or {})
    except Exception as exc:  # 计数读不到不该让整页 500
        logger.error(f"[admin] admission observability unavailable: {type(exc).__name__}")
        return {}


def _record_sample(now, attempts, denied, window_s=METRICS_WINDOW_S):
    """把本次读数记进采样环，返回环内的副本（老到新）。

    只保留「窗口开始前最近的那一个点」作为基线：全丢光会退化成没有分母的累计值，
    全留会随流量线性增长。``while`` 的第一个条件保证任何时刻至少有一个基线点。
    """
    with _overview_lock:
        _overview_samples.append((now, attempts, denied))
        while len(_overview_samples) > 1 and _overview_samples[1][0] < now - window_s:
            _overview_samples.popleft()
        while len(_overview_samples) > _OVERVIEW_SAMPLE_MAX:
            _overview_samples.popleft()
        return list(_overview_samples)


def _request_counters(samples, attempts, denied, now, window_s=METRICS_WINDOW_S):
    """通过率与拒绝率：能算窗口就算窗口，算不了就说清楚是哪一种口径。"""
    base = samples[0]
    delta_attempts = attempts - base[1]
    delta_denied = denied - base[2]

    if len(samples) >= 2 and (delta_attempts < 0 or delta_denied < 0):
        # 进程内计数被复位（重启/手动清零）：负增量是**证据**，不是可以 clamp 掉的噪音。
        return _unavailable("准入计数已重置，窗口比率不可用",
                            basis="none", window_s=window_s, samples=len(samples),
                            span_s=round(now - base[0], 3), attempts=None, denied=None,
                            pass_rate=None, denial_rate=None)
    if len(samples) >= 2:
        if delta_attempts == 0:
            return _unavailable("窗口内没有准入尝试",
                                basis="window", window_s=window_s,
                                samples=len(samples), span_s=round(now - base[0], 3),
                                attempts=0, denied=0, pass_rate=None, denial_rate=None)
        # 两个比率由同一个值派生（1 - d），相加恒等于 1：面板上的两个百分比
        # 不会因为各自取整而凑不出 100%。
        denial_rate = round(delta_denied / delta_attempts, 4)
        return {
            "available": True, "reason": "", "basis": "window",
            "window_s": window_s, "samples": len(samples),
            "span_s": round(now - base[0], 3),
            "attempts": delta_attempts, "denied": delta_denied,
            "pass_rate": round(1.0 - denial_rate, 4), "denial_rate": denial_rate,
        }
    if attempts <= 0:
        return _unavailable("尚无准入记录", basis="none", window_s=window_s,
                            samples=len(samples), span_s=0.0, attempts=0, denied=0,
                            pass_rate=None, denial_rate=None)
    # 只有一个采样点：给进程累计口径，并**明写** basis —— 它不叫「近 5 分钟」。
    denial_rate = round(denied / attempts, 4)
    return {
        "available": True, "reason": "", "basis": "process",
        "window_s": window_s, "samples": len(samples), "span_s": 0.0,
        "attempts": attempts, "denied": denied,
        "pass_rate": round(1.0 - denial_rate, 4), "denial_rate": denial_rate,
    }


def _throughput_series(samples):
    """实时吞吐：采样点之间的准入尝试速率。画不出线（点不足）就返回不可用。"""
    rates = []
    for (t0, a0, _d0), (t1, a1, _d1) in zip(samples, samples[1:]):
        span = t1 - t0
        delta = a1 - a0
        if span <= 0 or delta < 0:
            continue
        rates.append({"ts": round(t1, 3), "attempts_per_s": round(delta / span, 4)})
    if len(rates) < 2:
        # 两个速率点才画得出折线 = 三次采样（每次打开页面记一个点）。
        return {"available": False, "reason": "采样速率点不足（需要三次以上采样）",
                "rates": [], "polyline": "", "max_per_s": None, "span_s": None}
    peak = max(point["attempts_per_s"] for point in rates)
    span_s = rates[-1]["ts"] - rates[0]["ts"]
    return {"available": True, "reason": "", "rates": rates, "max_per_s": peak,
            "span_s": round(span_s, 3),
            "polyline": _polyline([point["attempts_per_s"] for point in rates])}


def _polyline(values, width=520, height=120):
    """速率序列 → SVG polyline 的点串（服务端算坐标，模板保持哑的）。

    锐利折线，不做平滑：主题是 Swiss 黑白，曲线插值在这里既没有信息量也不合调性。
    """
    if len(values) < 2:
        return ""
    top = max(values) or 1.0
    step = width / (len(values) - 1)
    return " ".join(
        f"{round(index * step, 2)},{round(height - (value / top) * height, 2)}"
        for index, value in enumerate(values)
    )


def _rejections(observation):
    """拒绝原因分布（§4.1 中间那块）：准入层的按原因/按类别计数与占比。

    占比优先用准入层自己算好的（它以**它自己的分母**为准）；某条只有计数没有占比时
    才用本页拿到的 attempts 补一个 —— 面板上写着 0.0% 的 120 次拒绝比空白更容易
    被当成「没问题」。
    """
    if not observation:
        return _unavailable("准入观测不可读", by_reason={}, by_category={},
                            rate_by_reason={}, rate_by_category={}, category_last_seen={},
                            attempts=None, denied=None)

    attempts = int(observation.get("attempts") or 0)

    def _rates(counts, known):
        rates = {}
        for name, count in (counts or {}).items():
            if name in known:
                rates[name] = known[name]
            else:
                rates[name] = round(count / attempts, 4) if attempts else 0.0
        return rates

    by_reason = observation.get("by_reason") or {}
    by_category = observation.get("by_category") or {}
    return {
        "available": True, "reason": "",
        "attempts": attempts,
        "denied": observation.get("denied", 0),
        "by_reason": by_reason,
        "by_category": by_category,
        "rate_by_reason": _rates(by_reason, observation.get("rate_by_reason") or {}),
        "rate_by_category": _rates(by_category, observation.get("rate_by_category") or {}),
        "category_last_seen": observation.get("category_last_seen") or {},
    }


def _account_counters():
    """账号一行（§4.1）：正常 / 检测中 / 退避中 / 挑战 / 死号。

    每行只数一次：死号登记优先（§1.2 第 11 行），其次是熔断态，再次是错误分类。
    ``dead_ids`` 与快照里的 ``anon_id`` 用同一个不可逆摘要函数，因此能对上号，
    而两边都不需要把 token 带出来。
    """
    from utils.antiban import anon_id, circuit

    try:
        rows = circuit.snapshot_all_circuit_states()
        dead_ids = {anon_id(token) for token in list(globals.antiban_dead_tokens)}
        # 挑战族（§1.2 第 7 行）与普通退避是两档，面板上必须分开数。词表直接取
        # circuit 的公开常量，不另抄一份字符串 —— 抄一份就会在下次改枚举时静默失配。
        challenge_kinds = frozenset({
            circuit.REASON_CF_CHALLENGE, circuit.REASON_POW,
            circuit.REASON_TURNSTILE, circuit.REASON_ARKOSE,
        })
    except Exception as exc:
        logger.error(f"[admin] account snapshot unavailable: {type(exc).__name__}")
        return _unavailable("账号快照不可读", total=None, normal=None, half_open=None,
                            backoff=None, challenge=None, dead=None)

    counts = {"normal": 0, "half_open": 0, "backoff": 0, "challenge": 0, "dead": 0}
    for row in rows:
        if row.get("anon_id") in dead_ids:
            counts["dead"] += 1
        elif row.get("state") == "OPEN":
            counts["challenge" if row.get("last_error_kind") in challenge_kinds
                   else "backoff"] += 1
        elif row.get("state") == "HALF_OPEN":
            counts["half_open"] += 1
        else:
            counts["normal"] += 1
    # 死号以**登记处**为准：已经从号池移除、但仍在死号表里的账号也必须被数到。
    counts["dead"] = max(counts["dead"], len(dead_ids))
    return {"available": True, "reason": "", "total": len(rows),
            "antiban_enabled": bool(getattr(configs, "enable_antiban", False)), **counts}


def _node_counters():
    """节点一行（§4.1）与降级告警：状态与「已降级多久」都来自节点快照。"""
    from utils import proxy_health

    try:
        rows = proxy_health.snapshot_all_nodes()
    except Exception as exc:
        logger.error(f"[admin] node snapshot unavailable: {type(exc).__name__}")
        return _unavailable("节点快照不可读", total=None, healthy=None, degraded=None,
                            unusable=None), []

    counts = {"healthy": 0, "degraded": 0, "unusable": 0}
    alerts = []
    for row in rows:
        state = row.get("state")
        if state in counts:
            counts[state] += 1
        else:
            continue
        if state == "healthy":
            continue
        # 年龄来自 state_since，不是「最近一次看到」—— 运营问的是「坏了多久」。
        since = row.get("state_since")
        age_s = max(0, int(time.time() - float(since))) if since else None
        label = "降级" if state == "degraded" else "不可用"
        node_id = str(row.get("node_id") or "")
        if age_s is None:
            alerts.append({"level": "warn", "text": f"节点 {node_id} 处于{label}状态"})
        else:
            minutes = age_s // 60
            age_text = f"{minutes} 分钟" if minutes else f"{age_s} 秒"
            alerts.append({"level": "warn", "text": f"节点 {node_id} 已{label} {age_text}"})
    return {"available": True, "reason": "", "total": len(rows), **counts}, alerts


def _seat_counters():
    """席位一行（§4.1）：已售 / 可售上限 / 空置。上限未配置时「空置」没有意义。"""
    from utils import pool_inventory
    try:
        snapshot = pool_inventory.snapshot()
        rows = [r for r in snapshot['rows'] if not r['archived']]
        return {'available': True, 'reason': '', 'occupied': sum(r['used'] for r in rows),
                'capacity': sum(max(0, r['size'] or 0) for r in rows),
                'vacant': sum(r['vacant'] for r in rows),
                'idle': sum(r['size'] is None and r['accepts_new'] for r in rows),
                'sold_out': not any(r['accepts_new'] for r in rows),
                'accounts': {'total': len(rows), 'healthy': sum(r['health']=='healthy' for r in rows),
                             'attention': sum(r['health']!='healthy' for r in rows)}}
    except Exception as exc:
        logger.error(f"[admin] seat snapshot unavailable: {type(exc).__name__}")
        return _unavailable('号池数据暂不可用', occupied=None, capacity=None, vacant=None, accounts={})


def _log_events(limit):
    """事件流：从运行日志里挑出算法层写下的匿名事件行。

    只用**严格形状**匹配并把捕获组重新拼进固定文案，不搬运原文：日志里除了这些
    事件还有别的东西（其中任何一行都可能带凭据），照抄原文就等于把那些东西一起
    端到页面上。
    """
    from utils.log_buffer import log_buffer

    try:
        records = log_buffer.snapshot(level="WARNING", limit=_EVENT_SCAN_LIMIT)
    except Exception as exc:
        logger.error(f"[admin] log buffer unavailable: {type(exc).__name__}")
        return _unavailable("运行日志缓冲不可读", events=[])

    events = []
    for record in records:
        message = record.get("msg") or ""
        for pattern, kind, template in _EVENT_PATTERNS:
            match = pattern.search(message)
            if not match:
                continue
            events.append({
                "ts": float(record.get("ts") or 0),
                "time": _fmt_clock(record.get("ts")),
                "kind": kind,
                "text": template.format(*match.groups()),
            })
            break
    events.sort(key=lambda item: item["ts"], reverse=True)
    return {"available": True, "reason": "", "events": events[:limit]}


def _collect_overview(events_limit=None, window_s=METRICS_WINDOW_S):
    """一次请求内的唯一采样点：四组计数 + 时序 + 拒绝分布（+ 事件流）。

    页面与三个接口都走这里。准入计数是进程内累加值，采样环靠「两次读数之差」给出
    窗口比率，因此**一个请求只能采一次**：分成两次会把窗口压成 0 秒，比率先变成
    0/0、再退化成累计值，面板上看起来还像那么回事。

    ``window_s`` 同时决定采样环保留多久与返回的 ``window_s``：认领了哪个窗口就必须
    按哪个窗口算，否则 1h 的响应里会装着一份 5 分钟的分母。
    """
    now = time.time()
    observation = _read_admission()
    attempts = int(observation.get("attempts") or 0)
    denied = int(observation.get("denied") or 0)
    samples = _record_sample(now, attempts, denied, window_s)

    accounts = _account_counters()
    nodes, alerts = _node_counters()
    seats = _seat_counters()
    requests = _request_counters(samples, attempts, denied, now, window_s)

    if seats.get("available") and seats.get("sold_out"):
        alerts.append({"level": "warn",
                       "text": "暂无可售供给，请在号池查看各规格余量"})
    if accounts.get("available") and accounts.get("challenge"):
        alerts.append({"level": "warn",
                       "text": f"{accounts['challenge']} 个账号处于挑战退服，需要人工处理"})
    if not getattr(configs, "enable_antiban", False):
        alerts.append({"level": "info",
                       "text": "antiban 未启用：退避 / 挑战 / 节点探测计数为零值"})

    payload = {
        "generated_at": now,
        "antiban_enabled": bool(getattr(configs, "enable_antiban", False)),
        "accounts": accounts,
        "nodes": nodes,
        "seats": seats,
        "requests": requests,
        "alerts": alerts,
        "series": _throughput_series(samples),
        "rejections": _rejections(observation),
    }
    if events_limit is not None:
        payload["events"] = _log_events(events_limit)
    return payload


def _fmt_clock(value) -> str:
    """时间戳 → 本地时钟（事件流的时间列与页头的采集时间都用它）。"""
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(value)))
    except (TypeError, ValueError):
        return "—"


async def routing_admin_overview_page(request: Request):
    """系统总览（§4.1）：与其余后台页同一道闸门、同一套布局、不缓存。"""
    require_ip_whitelist(request)
    check_rate_limit(f"admin-page:{get_client_key(request)}", 60, 60)
    if not get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    if not is_admin_authorized(request):
        return RedirectResponse(url=admin_login_path(), status_code=302)
    overview = _collect_overview(events_limit=20)
    return templates.TemplateResponse(
        "admin_overview.html",
        {
            "request": request,
            "api_prefix": api_prefix,
            "nav_active": "overview",
            "overview": overview,
            "generated_at": _fmt_clock(overview["generated_at"]),
        },
        headers={"Cache-Control": "no-store"},
    )


async def routing_admin_system_summary(request: Request):
    """§6.2 ``GET /admin/api/system/summary``：总览计数（与页面同一份构建器）。"""
    require_admin_auth(request)
    overview = _collect_overview()
    return JSONResponse(_summary_of(overview), headers={"Cache-Control": "no-store"})


def _summary_of(overview):
    """总览 payload 去掉时序与事件（接口契约里 summary 只管计数与告警）。"""
    return {key: value for key, value in overview.items()
            if key not in ("series", "rejections", "events")}


async def routing_admin_system_metrics(request: Request):
    """§6.2 ``GET /admin/api/system/metrics?window=5min``：吞吐与拒绝率时序。"""
    require_admin_auth(request)
    window = (request.query_params.get("window") or "5min").strip().lower()
    if window not in METRICS_WINDOWS:
        raise HTTPException(status_code=400,
                            detail="window 只支持 " + " / ".join(sorted(METRICS_WINDOWS)))
    window_s = METRICS_WINDOWS[window]
    overview = _collect_overview(window_s=window_s)
    return JSONResponse({
        "window": window,
        "window_s": window_s,
        "samples": overview["requests"]["samples"],
        "antiban_enabled": overview["antiban_enabled"],
        "requests": overview["requests"],
        "series": overview["series"],
        "rejections": overview["rejections"],
    }, headers={"Cache-Control": "no-store"})


async def routing_admin_events(request: Request):
    """§6.2 ``GET /admin/api/events?limit=20``：最近的降级 / 熔断 / 迁移 / 拒绝事件。"""
    require_admin_auth(request)
    raw = (request.query_params.get("limit") or "20").strip()
    try:
        limit = int(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="limit 必须是整数")
    limit = max(1, min(limit, MAX_EVENT_LIMIT))
    payload = _log_events(limit)
    return JSONResponse({"limit": limit, **payload}, headers={"Cache-Control": "no-store"})


# 系统总览（§4.0 的第一页）。三个接口是 §6.2 的数据契约，页面与后续的
# 号池 / 节点页共用同一份构建器。
app.add_api_route("/admin", routing_admin_overview_page, methods=["GET"], response_class=HTMLResponse)
app.add_api_route("/admin/api/system/summary", routing_admin_system_summary, methods=["GET"])
app.add_api_route("/admin/api/system/metrics", routing_admin_system_metrics, methods=["GET"])
app.add_api_route("/admin/api/events", routing_admin_events, methods=["GET"])
app.add_api_route("/admin/routing", routing_admin_page, methods=["GET"], response_class=HTMLResponse)
app.add_api_route("/admin/routing/data", routing_admin_data, methods=["GET"])
app.add_api_route("/admin/routing/save", routing_admin_save, methods=["POST"])
app.add_api_route("/admin/login", routing_admin_login_page, methods=["GET"], response_class=HTMLResponse)
app.add_api_route("/admin/login", routing_admin_login_submit, methods=["POST"])
app.add_api_route("/admin/logout", routing_admin_logout, methods=["POST"])
app.add_api_route("/admin/routing/account-bind", routing_admin_bind_account, methods=["POST"])
app.add_api_route("/admin/routing/accounts/import", routing_admin_import_accounts, methods=["POST"])
app.add_api_route("/admin/routing/accounts/parse-file", routing_admin_parse_file, methods=["POST"])
app.add_api_route("/admin/routing/accounts/delete", routing_admin_delete_account, methods=["POST"])
app.add_api_route("/admin/routing/accounts/refresh", routing_admin_refresh_account, methods=["POST"])
app.add_api_route("/admin/routing/accounts/refresh-all", routing_admin_refresh_all_accounts, methods=["POST"])
app.add_api_route("/admin/routing/test-proxy", routing_admin_test_proxy, methods=["POST"])
app.add_api_route("/admin/logs", routing_admin_logs_page, methods=["GET"], response_class=HTMLResponse)
app.add_api_route("/admin/logs/tail", routing_admin_logs_tail, methods=["GET"])
app.add_api_route("/admin/logs/download", routing_admin_logs_download, methods=["GET"])
app.add_api_route("/admin/harvester/accounts", routing_admin_harvester_list, methods=["GET"])
app.add_api_route("/admin/harvester/accounts", routing_admin_harvester_upsert, methods=["POST"])
app.add_api_route("/admin/harvester/accounts/delete", routing_admin_harvester_delete, methods=["POST"])
app.add_api_route("/admin/harvester/accounts/bulk-import", routing_admin_harvester_bulk_import, methods=["POST"])
app.add_api_route("/admin/harvester/report", routing_admin_harvester_report, methods=["POST"])
app.add_api_route("/admin/harvester/authorize/start", routing_admin_harvester_authorize_start, methods=["POST"])
app.add_api_route("/admin/harvester/authorize/exchange", routing_admin_harvester_authorize_exchange, methods=["POST"])
app.add_api_route("/admin/harvester/import-cookie", routing_admin_harvester_import_cookie, methods=["POST"])
app.add_api_route("/admin/api/users", routing_admin_users, methods=["GET"])
app.add_api_route("/admin/users/status", routing_admin_user_status, methods=["POST"])
app.add_api_route("/admin/audit", routing_admin_audit_page, methods=["GET"], response_class=HTMLResponse)
app.add_api_route("/admin/api/audit", routing_admin_audit, methods=["GET"])
app.add_api_route("/admin/antiban/metrics", routing_admin_antiban_metrics, methods=["GET"])
app.add_api_route("/admin/orders", routing_admin_orders_page, methods=["GET"], response_class=HTMLResponse)
app.add_api_route("/admin/orders/data", routing_admin_orders_data, methods=["GET"])
app.add_api_route("/admin/orders/detail", routing_admin_order_detail, methods=["GET"])
app.add_api_route("/admin/orders/refund", routing_admin_order_refund, methods=["POST"])
app.add_api_route("/admin/orders/fulfil", routing_admin_order_fulfil, methods=["POST"])
app.add_api_route("/admin/orders/flag", routing_admin_order_flag, methods=["POST"])
app.add_api_route("/admin/orders/reconcile", routing_admin_order_reconcile, methods=["POST"])

# 支付设置（后台可改、持久化即时生效）。与订单页同样**无条件**挂载：§4.0 把
# /admin/payments 列为后台入口，系统总览的导航直接链到它 —— 只挂在带 API_PREFIX 的
# 形态下，等于让未配前缀的部署从总览点出一个 404。
from gateway import admin_payments

app.add_api_route("/admin/payments", admin_payments.page, methods=["GET"], response_class=HTMLResponse)
app.add_api_route("/admin/payments/data", admin_payments.data, methods=["GET"])
app.add_api_route("/admin/payments/save", admin_payments.save, methods=["POST"])

if api_prefix:
    app.add_api_route(f"/{api_prefix}/admin", routing_admin_overview_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route(f"/{api_prefix}/admin/api/system/summary", routing_admin_system_summary, methods=["GET"])
    app.add_api_route(f"/{api_prefix}/admin/api/system/metrics", routing_admin_system_metrics, methods=["GET"])
    app.add_api_route(f"/{api_prefix}/admin/api/events", routing_admin_events, methods=["GET"])
    app.add_api_route(f"/{api_prefix}/admin/routing", routing_admin_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route(f"/{api_prefix}/admin/routing/data", routing_admin_data, methods=["GET"])
    app.add_api_route(f"/{api_prefix}/admin/routing/save", routing_admin_save, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/login", routing_admin_login_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route(f"/{api_prefix}/admin/login", routing_admin_login_submit, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/logout", routing_admin_logout, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/routing/account-bind", routing_admin_bind_account, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/routing/accounts/import", routing_admin_import_accounts, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/routing/accounts/parse-file", routing_admin_parse_file, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/routing/accounts/delete", routing_admin_delete_account, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/routing/accounts/refresh", routing_admin_refresh_account, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/routing/accounts/refresh-all", routing_admin_refresh_all_accounts, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/routing/test-proxy", routing_admin_test_proxy, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/logs", routing_admin_logs_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route(f"/{api_prefix}/admin/logs/tail", routing_admin_logs_tail, methods=["GET"])
    app.add_api_route(f"/{api_prefix}/admin/logs/download", routing_admin_logs_download, methods=["GET"])
    app.add_api_route(f"/{api_prefix}/admin/harvester/accounts", routing_admin_harvester_list, methods=["GET"])
    app.add_api_route(f"/{api_prefix}/admin/harvester/accounts", routing_admin_harvester_upsert, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/harvester/accounts/delete", routing_admin_harvester_delete, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/harvester/accounts/bulk-import", routing_admin_harvester_bulk_import, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/harvester/report", routing_admin_harvester_report, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/harvester/authorize/start", routing_admin_harvester_authorize_start, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/harvester/authorize/exchange", routing_admin_harvester_authorize_exchange, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/harvester/import-cookie", routing_admin_harvester_import_cookie, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/api/users", routing_admin_users, methods=["GET"])
    app.add_api_route(f"/{api_prefix}/admin/users/status", routing_admin_user_status, methods=["POST"])
    app.add_api_route(f"/{api_prefix}/admin/audit", routing_admin_audit_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route(f"/{api_prefix}/admin/api/audit", routing_admin_audit, methods=["GET"])
    app.add_api_route(f"/{api_prefix}/admin/antiban/metrics", routing_admin_antiban_metrics, methods=["GET"])
    # 订单管理（对账 / 退款 / 补单）
    for _p in dict.fromkeys(("", f"/{api_prefix}" if api_prefix else "")):
        app.add_api_route(f"{_p}/admin/orders", routing_admin_orders_page, methods=["GET"], response_class=HTMLResponse)
        app.add_api_route(f"{_p}/admin/orders/data", routing_admin_orders_data, methods=["GET"])
        app.add_api_route(f"{_p}/admin/orders/detail", routing_admin_order_detail, methods=["GET"])
        app.add_api_route(f"{_p}/admin/orders/refund", routing_admin_order_refund, methods=["POST"])
        app.add_api_route(f"{_p}/admin/orders/fulfil", routing_admin_order_fulfil, methods=["POST"])
        app.add_api_route(f"{_p}/admin/orders/flag", routing_admin_order_flag, methods=["POST"])
        app.add_api_route(f"{_p}/admin/orders/reconcile", routing_admin_order_reconcile, methods=["POST"])

    # 支付设置（后台可改、持久化即时生效）
    from gateway import admin_payments
    for _p in dict.fromkeys(("", f"/{api_prefix}" if api_prefix else "")):
        app.add_api_route(f"{_p}/admin/payments", admin_payments.page, methods=["GET"], response_class=HTMLResponse)
        app.add_api_route(f"{_p}/admin/payments/data", admin_payments.data, methods=["GET"])
        app.add_api_route(f"{_p}/admin/payments/save", admin_payments.save, methods=["POST"])
