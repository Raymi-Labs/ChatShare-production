import json
import hashlib
from utils.request_timing import timed
import re
import uuid
from urllib.parse import urlencode

from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from app import app, templates
from chatgpt.authorization import verify_token
from gateway.frontend_sync import (get_frontend_template, get_cached_frontend,
                                   compose_frontend, refreshed_frontend_context, current_frontend_request, FrontendSessionError)
from chatgpt.fp import get_fp
from gateway.identity import build_session, local_chat_session
from gateway import chat_access
from gateway.chat_ui_policy import inject_chat_ui_policy
from gateway.streamed_bootstrap import strip_streamed_identity_queries as _strip_streamed_identity_queries
from gateway.reverseProxy import get_real_req_token, resolve_seed_token
from utils.Logger import logger


# 官网 HTML 里的 client-bootstrap：<script type="application/json" id="client-bootstrap" nonce="...">JSON</script>
_CLIENT_BOOTSTRAP_RE = re.compile(
    r'(<script\b[^>]*\bid="client-bootstrap"[^>]*>)(.*?)(</script>)',
    re.DOTALL,
)


def _stable_device_id(user_id: str, salt: str) -> str:
    """按种子用户派生稳定 device id，替换 statsig 里 owner 的设备指纹。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"chat2api:{salt}:{user_id}"))


def _sanitize_statsig_payload(payload: str, session: dict) -> str:
    """statsigPayload 内嵌 owner 的 user 对象（userID/email/account_id/设备 ID），
    替换为种子账号身份；gate/config 评估值保持不变（服务端已预评估，客户端不重评）。
    解析失败原样返回——其中只有弱分析属性，无凭据。"""
    try:
        data = json.loads(payload)
    except Exception:
        return payload
    user = data.get("user")
    if not isinstance(user, dict):
        return payload

    su = session.get("user") or {}
    account = session.get("account") or {}
    user_id = su.get("id") or ""
    account_id = account.get("id") or ""
    plan_type = account.get("planType") or "free"

    user["userID"] = user_id
    user["email"] = su.get("email") or ""
    custom_ids = user.get("customIDs")
    if isinstance(custom_ids, dict):
        for k in ("account_id", "workspace_id"):
            if k in custom_ids:
                custom_ids[k] = account_id
        for k in ("stableID", "WebAnonymousCookieID", "DeviceId"):
            if k in custom_ids:
                custom_ids[k] = _stable_device_id(user_id, k)
    custom = user.get("custom")
    if isinstance(custom, dict):
        if "account_user_id" in custom:
            custom["account_user_id"] = user_id
        if "account_id" in custom:
            custom["account_id"] = account_id
        if "plan_type" in custom:
            custom["plan_type"] = plan_type
        if "is_paid" in custom:
            custom["is_paid"] = plan_type not in ("free", "")
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _rewrite_client_bootstrap(html: str, session: dict) -> str:
    """把 client-bootstrap 的身份字段替换为种子账号身份，保留其余全部启动配置。

    client-bootstrap 不是一小段身份凭据，而是前端应用的完整启动状态（statsigPayload
    特性开关约 477KB、sessionId、entryContext、cluster、locale 等 40+ 键，共约 510KB，
    占整页 90%）。整体替换会让前端启动时 JSON.parse(undefined) 崩溃、页面只剩裸壳。
    因此只外科手术式覆盖身份/凭据字段：session 换成种子账号合成 session、user 同步覆盖、
    statsigPayload 内嵌的 owner userID/email/account_id/设备 ID 脱敏后保留。
    解析失败时回退整体替换——宁可页面降级，也不能把 owner 凭据原样下发。
    """
    _bs = chr(92)  # 反斜杠，用于拼出脚本内 unicode 转义序列
    def _repl(m):
        try:
            data = json.loads(m.group(2))
            data["authStatus"] = "logged_in"
            # Account-scoped cached HTML often retains the owner's English locale.
            # All mirror tiers use the official Simplified Chinese message catalog.
            data["locale"] = "zh-CN"
            source_session = data.get("session") or {}
            # The fetcher has verified this source account; preserve actual plan,
            # workspace and subscription fields instead of synthetic defaults.
            from gateway.identity import sanitize_session
            data["session"] = (local_chat_session(source_session) if chat_access.current() else
                               sanitize_session(source_session) if source_session.get('account') else session)
            data["user"] = data["session"].get("user") or {}
            sp = data.get("statsigPayload")
            if isinstance(sp, str) and sp:
                data["statsigPayload"] = _sanitize_statsig_payload(sp, data["session"])
            bootstrap = json.dumps(data, ensure_ascii=False, separators=(",", ":"))

        except Exception as e:
            logger.warning(f"[chatgpt_html] bootstrap parse failed; fallback full replace: {e}")
            bootstrap = json.dumps({"authStatus": "logged_in", "session": session, "locale": "zh-CN"}, ensure_ascii=False)
        # 脚本内转义 < > &，避免破坏 <script> 边界 / HTML 解析
        bootstrap = bootstrap.replace("&", _bs + "u0026").replace("<", _bs + "u003c").replace(">", _bs + "u003e")
        return m.group(1) + bootstrap + m.group(3)

    html, n = _CLIENT_BOOTSTRAP_RE.subn(_repl, html)
    if n == 0:
        raise FrontendSessionError('Official frontend bootstrap cannot be sanitized')
    # Match the document language to the client catalog (including cached shells).
    html = re.sub(r'(<html\b[^>]*?)\s+lang=["\'][^"\']*["\']',
                  r'\1 lang="zh-CN"', html, count=1, flags=re.IGNORECASE)
    # Current official builds stream a second identity source after bootstrap.
    # Do not let upstream query results race the local session and trigger the
    # official account-change reload loop. Normal API queries are projected.
    try:
        return _strip_streamed_identity_queries(html)
    except (ValueError, TypeError) as exc:
        raise FrontendSessionError('Official identity hydration cannot be sanitized') from exc


def _personal_page_loader(html: str, path: str, image_data=None) -> str:
    """Add personal-page loader data to the root-shell SSR reference table.

    Client navigation uses .data; a direct load consumes SSR loaderData
    instead. Both must describe the same route, without upstream identity data.
    """
    route = {'/gpts':'routes/gpts._index', '/images':'routes/($lang).images._index'}.get(path.rstrip('/'))
    if route is None:
        return html
    data = {'kind':'store', 'referrer':'/'} if path.rstrip('/') == '/gpts' else image_data
    if data is None:
        raise FrontendSessionError('Personal page loader is unavailable')
    pattern = r'(window\.__reactRouterContext\.streamController\.enqueue\()("(?:[^"\\]|\\.)*")(\);)'
    applied = False
    def replace(match):
        nonlocal applied
        stream = json.loads(match[2])
        try:
            table = json.loads(stream)
        except ValueError:
            return match[0]  # Deferred promise chunks are not loader tables.
        if not isinstance(table, list) or not table or not isinstance(table[0], dict):
            return match[0]
        loader_index = next((value for key, value in table[0].items()
                             if key.startswith('_') and table[int(key[1:])] == 'loaderData'), None)
        if loader_index is None:
            return match[0]
        loaders = table[loader_index]
        def encode(value):
            index = len(table)
            table.append(None)
            table[index] = ({'_' + str(encode(k)): encode(v) for k, v in value.items()}
                            if isinstance(value, dict) else value)
            return index
        loaders['_' + str(encode(route))] = encode(data)
        applied = True
        return match[1] + json.dumps(json.dumps(table, separators=(',', ':')) + '\n').replace('<', '\\u003c') + match[3]
    html = re.sub(pattern, replace, html)
    # The root shell imports only its own matched route modules. Load the page
    # module before React Router initializes, so it uses the SSR loader above.
    html, modules = re.subn(r'(import\("/cdn/assets/entry\.client-[^"]+"\);)',
        f'window.__reactRouterRouteModules[{json.dumps(route)}] = await import('
        f'window.__reactRouterManifest.routes[{json.dumps(route)}].module);\n' + r'\1', html)
    if not applied or modules != 1:
        raise FrontendSessionError('Personal page loader is unavailable')
    return html


@app.get("/", response_class=HTMLResponse)
async def chatgpt_html(request: Request):
    # Preserve authenticated Chat and explicit-token entry. Anonymous website
    # visitors get server-rendered product content; signed-in users keep Dashboard.
    if chat_access.current():
        return await _render_account_page(request, chat_access.current().owner)
    token = request.query_params.get("token")
    if not token:
        from gateway.user import _current_email
        from gateway.landing import landing_page
        try:
            _current_email(request)
        except HTTPException as exc:
            if exc.status_code != 401:
                raise
            response = await landing_page(request)
        else:
            response = RedirectResponse(url="/dashboard", status_code=302)
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    if token.startswith("frontend-proof-"):
        from gateway.landing import require_dev_access
        require_dev_access()
    if not chat_access.current() and not _entitled(token):
        # 套餐过期 / 未购买：入口直接拦掉，不渲染聊天页。
        # seed 是永久凭据，收藏了带 token 的链接也绕不过去。
        return RedirectResponse(url="/store?expired=1", status_code=302)
    if token.startswith("frontend-proof-"):
        # Trial aliases are explicit tier handles; repair stale sticky bindings
        # before resolving the account so direct links behave like /try buttons.
        from gateway.landing import ensure_core_trial_bindings
        ensure_core_trial_bindings([
            ("Free", "frontend-proof-free-1", "free"),
            ("Plus 一", "frontend-proof-plus-2", "plus"),
            ("Plus 二", "frontend-proof-plus-3", "plus"),
            ("Pro 一", "frontend-proof-pro-1", "pro"),
        ])
    return await _render_account_page(request, token)


def _entitled(seed: str) -> bool:
    """该 seed 当前是否有权进聊天。

    非 SaaS seed（运营者 / 直传 token）返回 True —— 车队运营侧不受 SaaS 权益约束。

    这里只决定「要不要渲染这张 HTML 页」，真正的闸在 ``enforce_tier``：数据层故障时
    页面照渲染（不把运营者挡在门外），但任何会话请求都会被 enforce_tier 拦成 503，
    所以放行一张静态页并不构成白拿。
    """
    try:
        from utils import entitlements
        tier = entitlements.effective_tier(seed)
        return tier is None or bool(tier)
    except Exception as e:
        logger.warning(f"[chatgpt_html] entitlement check failed, rendering page anyway: {e}")
        return True


@app.get('/c/{conversation_id}', response_class=HTMLResponse)
async def conversation_page(request: Request, conversation_id: str):
    """Reload an owned conversation without changing the bare-root contract."""
    import utils.globals as globals
    # 走统一的身份解析入口，而不是直接读 cookie：会话归属键必须是**当前有效**的
    # 身份，否则一次开发运行留下的公开别名（frontend-proof-*）在闸门关闭后仍然是
    # 一把能问出「这个会话存在吗」的钥匙。resolve_seed_token 读的仍是 token cookie
    # （仅在缺失时回退 Authorization 头），并对被禁用的别名 fail-closed。
    token = resolve_seed_token(request)
    # The official client uses WEB UUIDs before a conversation is persisted.
    # Reload the bare shell rather than treating that temporary ID as history.
    if re.fullmatch(r'WEB:[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', conversation_id):
        if not chat_access.current() and not _entitled(token):
            return RedirectResponse(url="/store?expired=1", status_code=302)
        return RedirectResponse(url="/", status_code=303)
    entry = chat_access.history_entry(token)
    if conversation_id not in entry.get('conversations', []):
        raise HTTPException(status_code=404, detail='Conversation not found')
    if not chat_access.current() and not _entitled(token):
        return RedirectResponse(url="/store?expired=1", status_code=302)
    return await _render_account_page(request, token)


def _retry_url(request: Request) -> str:
    """「重试」按钮指向的地址：同一个入口，token 重新编码一遍再拼回去。

    重新编码而不是原样回填 ``request.url.query``：链接的值来自地址栏，必须只以
    「查询参数」的身份出现，不能把原始字节直接拼进 href。
    """
    token = request.query_params.get('token')
    path = request.url.path or '/'
    if token:
        return f"{path}?{urlencode({'token': token})}"
    return path


# 「这张页面为什么打不开」对用户只有两种有意义的分叉，两者的下一步不同：
#   no_account          这个入口还没有绑上可用的上游账号（分配未完成 / 没有容量）
#   session_unavailable 账号解析出来了，但它的官网会话没能合成（会话失效 / 上游不可用）
# 第三种 upstream_unavailable 只用于「账号没问题、官网页面暂时拿不到」。
_CHAT_UNAVAILABLE = {
    'no_account': {
        'title': '这个入口还没有可用账号',
        'body': '你的套餐入口暂时没有绑定到可用的 ChatGPT 账号，通常是账号分配还没完成。'
                '回到 Dashboard 点一次「重试分配」，分配完成后这个入口会自动可用。',
    },
    'session_unavailable': {
        'title': '账号会话暂时不可用',
        'body': '已绑定的账号这次没能解析出有效会话（会话可能刚失效，或上游暂时不可用）。'
                '稍等片刻再点「重试」通常就会恢复。',
    },
    'upstream_unavailable': {
        'title': '官网会话暂时不可用',
        'body': '这个入口对应的账号暂时取不到官网页面，通常是对上游的临时故障。'
                '稍等片刻再点「重试」即可。',
    },
}


def _chat_unavailable(request: Request, reason: str):
    """付费用户走到死路时的页面：说明发生了什么 + 站内可点的下一步。

    这张页面取代了两个旧出口：

      * ``login_html``（运营者入口页）—— 屏幕上只有 RefreshToken / AccessToken /
        SeedToken 三个输入框，**没有一个站内链接**，付费用户既不知道发生了什么，
        也没有回去的路，只能按浏览器后退。运营者的页面只给运营者。
      * ``_website_unavailable`` 的两行裸 HTML —— 连站内导航都没有，而且对着付费用户
        说「请运营者检查该账号的会话配置」，那是给运营者看的话。

    状态码保持 503（服务端暂时不可用、可重试），与既有的两个出口一致。
    """
    ctx = _CHAT_UNAVAILABLE.get(reason) or _CHAT_UNAVAILABLE['upstream_unavailable']
    return templates.TemplateResponse(
        'chat_unavailable.html',
        {'request': request, 'title': ctx['title'], 'body': ctx['body'],
         'retry_url': _retry_url(request), 'nav_active': '', 'email': ''},
        status_code=503,
        headers={'Cache-Control': 'no-store'},
    )


@timed("html")
async def _render_account_page(request: Request, token: str):

    # 会话隔离：解析 SeedToken -> 账号 access_token，合成该账号的 session 身份
    #
    # 两条失败的归属不同，且都**不再**回落 gateway.login.login_html：
    #   * get_real_req_token 失败 = 这个 seed 没有解析出上游账号
    #   * verify_token / build_session 失败 = 账号有了，但它的官网会话用不了
    # 判据是「哪一步抛的异常」而不是异常文案 —— 文案会改，调用点不会。
    try:
        req_token = await get_real_req_token(token)
    except Exception as e:
        if not (isinstance(e, HTTPException) and e.status_code == 503):
            logger.warning(
                f"[chatgpt_html] resolve seed account failed status="
                f"{getattr(e, 'status_code', type(e).__name__)}"
            )
        return _chat_unavailable(request, 'no_account')

    try:
        from utils import store
        started = store.get_account_snapshot(token=req_token)
        access_token = await verify_token(req_token) or ""
        req_token, access_token = current_frontend_request(started, req_token, access_token)
    except Exception as e:
        if not (isinstance(e, HTTPException) and e.status_code == 503):
            logger.warning(
                f"[chatgpt_html] verify bound account failed status="
                f"{getattr(e, 'status_code', type(e).__name__)}"
            )
        return _chat_unavailable(request, 'session_unavailable')

    if not access_token:
        # 账号解析出来了却没换来 access_token（无绑定 / 没有可用容量）。
        return _chat_unavailable(request, 'no_account')

    session = local_chat_session({}) if chat_access.current() else build_session(access_token)
    if not session:
        # 账号是有的，但它的凭据解不出会话身份（token 不是可解析的 JWT / 已失效）。
        # 以前这里下发 login_html，等于把付费用户送到运营者的 token 输入页。
        return _chat_unavailable(request, 'session_unavailable')

    # 官网最新 logged_in 版 HTML（client-bootstrap 里是 owner 身份，重写为种子账号身份）
    try:
        fetched_html = await get_frontend_template(req_token, access_token, get_fp(req_token).copy())
        context = (refreshed_frontend_context(started, req_token, access_token)
                   if started is not None else get_cached_frontend(req_token, access_token))
        html = compose_frontend(context) if context else fetched_html
        if not html:
            raise FrontendSessionError('Website context needs revalidation')
        html = _rewrite_client_bootstrap(html, session)
        image_data = None
        if request.url.path.rstrip('/') == '/images':
            from gateway.reverseProxy import chatgpt_reverse_proxy
            response = await chatgpt_reverse_proxy(request, 'images.data')
            try:
                table = json.loads(response.body.decode().splitlines()[0])
                def fields(index):
                    return {table[int(key[1:])]: value for key, value in table[index].items()}
                wrapper = fields(fields(0)['routes/($lang).images._index'])
                values = fields(wrapper['data'])
                names = ('imagesTitleVersion', 'noAuthImagesAppComposerEnabled',
                         'isNoAuthImageGenPromptCarryoverEnabled')
                image_data = {key: table[values[key]] for key in names}
                if not isinstance(image_data['imagesTitleVersion'], str) or any(
                        type(image_data[key]) is not bool for key in names[1:]):
                    raise ValueError('Invalid image loader')
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                raise FrontendSessionError('Personal page loader is unavailable') from None
            finally:
                if response.background:
                    await response.background()
        html = _personal_page_loader(html, request.url.path, image_data)
        preparation_context = None
        if chat_access.current() and request.url.path == '/':
            preparation_context = hashlib.sha256(
                request.cookies.get('__Host-chatshare-session', '').encode()).hexdigest()
        html = inject_chat_ui_policy(html, preparation_context=preparation_context)
    except FrontendSessionError as exc:
        # FrontendSessionError reasons are fixed credential-free diagnostics.
        from utils.diagnostics import bind, event, exception_fields
        bind(reason='frontend_unavailable')
        event('frontend_failed', **exception_fields(exc))
        logger.warning(f"[chatgpt_html] frontend unavailable reason={exc}")
        return _chat_unavailable(request, 'upstream_unavailable')

    # 清空本地存储，避免不同用户间的前端状态串扰
    clear_script = "<script>localStorage.clear();</script>"
    html = html.replace("</head>", clear_script + "</head>", 1)

    response = HTMLResponse(content=html, headers={'Cache-Control': 'no-store'})
    if preparation_context:
        response.headers.update({'Supports-Loading-Mode': 'credentialed-prerender',
                                 'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
                                 'Content-Security-Policy': "frame-ancestors 'none'"})
    # 用户标识 cookie（SeedToken / access_token），gateway 反代时据此识别用户
    if not chat_access.current():
        response.set_cookie("token", value=token, expires="Thu, 01 Jan 2099 00:00:00 GMT")
    # Integrity state belongs to this account's page response.  Auth-session
    # responses deliberately do not set it, preventing a delayed old-account
    # refresh from overwriting a newly selected account's browser state.
    integrity_state = (context or {}).get('cookies', {}).get('__Secure-oai-is')
    if integrity_state:
        response.set_cookie('__Secure-oai-is', integrity_state, secure=True,
                            httponly=False, samesite='lax')
    else:
        response.delete_cookie('__Secure-oai-is', secure=True, httponly=False, samesite='lax')
    # 不再把 owner 的 session cookie 下发到用户浏览器（凭据泄漏）；
    # 上游认证由 gateway 服务端注入（reverseProxy 里 get_session_cookie）。
    return response
