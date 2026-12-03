"""Fetch authenticated bootstrap with the bound account's own website session.

Dynamic state expires after 60 seconds, including build/permission evaluations.
Static assets remain shared. Raw credentials stay in server memory/local archives.
"""
from utils.request_timing import timed
import copy
import asyncio
import hashlib
import html as _html
import json
import math
import random
import re
import time
from pathlib import Path

from curl_cffi import requests as cffi_requests
from starlette.concurrency import run_in_threadpool

from gateway.identity import decode_jwt_payload
from utils.Logger import logger
from utils.upstream_challenge import (
    CHALLENGE_BACKOFF_SECONDS,
    CHALLENGE_RETRIES,
    is_bot_challenge,
)

SESSION_ARCHIVE_DIR = Path('data/private/account-sessions')
SESSION_COOKIE_FILE = 'data/session_cookie.txt'
TEMPLATE_TTL = 60
_FETCH_IMPERSONATE = 'chrome150'
_FETCH_UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
             'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36')
_template_cache = {}
_static_shell_cache = {}
_inflight = {}
_BOOTSTRAP = re.compile(r'<script\b[^>]*\bid="client-bootstrap"[^>]*>(.*?)</script>', re.S)
_COOKIE_NAME = '__Secure-next-auth.session-token'
_BOOTSTRAP_MARKER = '__CHAT2API_DYNAMIC_BOOTSTRAP__'


class FrontendSessionError(RuntimeError):
    """Safe, credential-free error suitable for the mirror entry page."""
    def __init__(self, message, *, maintenance_state='retry_wait', retry_after=0):
        super().__init__(message)
        self.maintenance_state, self.retry_after = maintenance_state, retry_after


# 擦除上游 SSR 标记里的账号持有者身份。``_rewrite_client_bootstrap`` 只重写
# client-bootstrap 的 JSON，而真实姓名还留在**服务端渲染的标记**里：侧栏头像按钮的
# ``aria-label="<姓名>  Pro, open profile menu"`` 与紧邻的可见文本节点。
# React 接管后会用自己的匿名 session 覆盖它，所以表现为「首屏闪现真名」
# （2026-09-13 浏览器实测：13ms 时在 DOM 里，305ms 时已被覆盖）。
#
# 在**取回时**擦除而不是在渲染时擦除，有两个好处：缓存产物本身就是干净的；
# 且 ``_static_shell`` 才真正与账号无关 —— 否则不同姓名的账号会算出不同的
# ``build_key``，把本来可复用的模板壳按姓名打散。
_ANON_NAME = 'ChatGPT'

# 一个人的显示名不会在标记里出现这么多次（实测 Plus/Pro 页各 2 处）。超过它说明
# 这个串其实是页面自己的词（正文里的普通词之类），全局替换可能改坏内容 —— 宁可
# 这个账号的名字擦不掉，也不能交付一张坏页面。``<script>`` 已由
# ``_scrub_outside_scripts`` 结构性排除，这里的阈值只是兜底。
_SCRUB_MAX_OCCURRENCES = 16

# 内联脚本块（含 ``<script type="application/json">`` 的 bootstrap）。
# 圈出来是为了**不碰**它：一个名叫 Max 的账号持有者不该把内联脚本里的 MaxRetries
# 一起改掉。bootstrap 里那份真名由 ``_rewrite_client_bootstrap`` 的
# ``sanitize_session`` 处理，且那条路径 fail-closed（定位不到 bootstrap 就
# ``FrontendSessionError``），不会把未脱敏的 session 下发。
_SCRIPT_BLOCK = re.compile(r'<script\b[^>]*>.*?</script>', re.S)


def _scrub_outside_scripts(html, form, replacement):
    """只在 ``<script>`` 块之外替换；返回 ``(新 html, 命中数)``。"""
    parts = []
    hits = 0
    last = 0
    for match in _SCRIPT_BLOCK.finditer(html):
        segment = html[last:match.start()]
        hits += segment.count(form)
        parts.append(segment.replace(form, replacement))
        parts.append(match.group(0))
        last = match.end()
    tail = html[last:]
    hits += tail.count(form)
    parts.append(tail.replace(form, replacement))
    return ''.join(parts), hits


def _scrub_owner_identity(html, session):
    """把账号持有者的显示名从上游 HTML 里换成匿名名；返回 ``(html, 替换次数)``。

    判据从严，宁可少擦也不能误伤正文：

      - 只处理非空字符串，且长度 >= 3；
      - 已经等于匿名名的直接跳过（上游偶尔就以通用名渲染，无事可做）；
      - 全等替换，不做大小写折叠 —— 侧栏文本区分大小写，折叠会误伤普通词；
      - **不碰 `<script>` 块**：那里是代码（``MaxRetries``）与 bootstrap JSON，
        前者改不得，后者另有归属（见 `_SCRIPT_BLOCK`）。真正的泄漏点在 SSR 标记里
        —— 头像按钮的 ``aria-label`` 与相邻文本节点，两处都在脚本之外；
      - 擦完仍超过 ``_SCRUB_MAX_OCCURRENCES`` 次的不动：那只说明这个串是页面自己的
        词，替换会改坏内容。

    转义形态一并替换：SSR 标记里的名字可能已经是 ``O&#x27;Connor`` 或 ``Jos\\u00e9``，
    只替换原串等于对带撇号与非 ASCII 的名字完全失效。

    姓名来自**同一份文档**的 bootstrap session，因此不需要额外参数，
    也不会与调用方传入的身份不一致（不一致时 ``_fetch_official_html_sync``
    早就以 identity mismatch 拒绝了）。
    """
    if not html:
        return html, 0
    user = session.get('user') or {}
    account = session.get('account') or {}
    names = {user.get('name'), account.get('name'), account.get('account_name')}
    scrubbed = 0
    expected = 0
    for name in names:
        if not isinstance(name, str):
            continue
        name = name.strip()
        if len(name) < 3 or name == _ANON_NAME:
            continue
        expected += 1
        for form in _name_forms(name):
            replaced, hits = _scrub_outside_scripts(html, form, _ANON_NAME)
            if not hits or hits > _SCRUB_MAX_OCCURRENCES:
                continue
            html = replaced
            scrubbed += hits
    if expected and not scrubbed:
        # 上游换了渲染方式、或名字只以我们没预料到的形态出现。不改变行为，
        # 但让「擦除静默失效」在日志里查得到 —— 这条链路的失败模式是隐私泄漏，
        # 不能只靠「没报错」判断它还在工作。
        logger.warning('[frontend_sync] owner identity present but nothing matched')
    return html, scrubbed


def _name_forms(name):
    """一个显示名在 HTML 里可能的写法：原串、HTML 转义、脚本内 unicode 转义。"""
    forms = {name}
    try:
        escaped = _html.escape(name, quote=True)
        if escaped != name:
            forms.add(escaped)
        if _html.escape(name, quote=False) != name:
            forms.add(_html.escape(name, quote=False))
    except Exception:
        pass
    if any(ord(ch) > 127 for ch in name):
        # <script> 里的 JSON 会把非 ASCII 写成 \\uXXXX
        try:
            forms.add(''.join(ch if ord(ch) < 128 else '\\u%04x' % ord(ch) for ch in name))
            forms.add(''.join(ch if ord(ch) < 128 else '\\u%04X' % ord(ch) for ch in name))
        except Exception:
            pass
    return forms


def _static_shell(html):
    """Return the build-specific HTML shell with account state removed."""
    return _BOOTSTRAP.sub(lambda m: m.group(0).replace(m.group(1), _BOOTSTRAP_MARKER, 1), html, count=1)


def _build_key(html):
    return hashlib.sha256(_static_shell(html).encode()).hexdigest()


def compose_frontend(context):
    """Compose a cached static shell with the verified account bootstrap."""
    html = context.get('html', '')
    shell = context.get('static_shell')
    if not shell:
        return html
    match = _BOOTSTRAP.search(html)
    if not match:
        return html
    bootstrap = match.group(1)
    return shell.replace(_BOOTSTRAP_MARKER, bootstrap, 1)


def _account_id(token):
    return decode_jwt_payload(token).get('https://api.openai.com/auth', {}).get('chatgpt_account_id')


def _access_token_current(token):
    expiry = decode_jwt_payload(token).get('exp')
    return (type(expiry) in (int, float) and math.isfinite(expiry)
            and expiry > time.time())


def _session_cookies(value):
    pieces = value.removeprefix('sess-').split('|||')
    if not value or any(not piece for piece in pieces):
        raise FrontendSessionError('Website session is missing')
    return {_COOKIE_NAME + ('.' + str(i) if len(pieces) > 1 else ''): piece
            for i, piece in enumerate(pieces)}


def _credentials(req_token, account_id):
    # A stored SessionToken is already the credential selected by pool routing.
    if req_token.startswith('sess-'):
        return _session_cookies(req_token)
    matches = []
    for path in sorted(SESSION_ARCHIVE_DIR.glob('*.json')):
        if path.name == 'index.json':
            continue
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            raise FrontendSessionError('Website session archive cannot be read') from None
        if record.get('account', {}).get('id') == account_id:
            matches.append(record.get('sessionToken', ''))
    if matches:
        if len(set(matches)) != 1:
            raise FrontendSessionError('Conflicting website sessions for this account')
        return _session_cookies(matches[0])
    # Legacy Free cookie is accepted only after upstream identity verification.
    # It is never injected directly into another account's backend requests.
    try:
        raw = Path(SESSION_COOKIE_FILE).read_text().strip()
    except OSError:
        raise FrontendSessionError('No website session configured for this account') from None
    cookies = dict(piece.strip().split('=', 1) for piece in raw.split(';') if '=' in piece)
    if not any(key == _COOKIE_NAME or key.startswith(_COOKIE_NAME + '.') for key in cookies):
        raise FrontendSessionError('Website session is missing')
    return cookies


@timed("frontend_origin")
def _fetch_official_html_sync(cookies, account_id, fingerprint, credential_commit=None):
    session = cffi_requests.Session(
        # Preserve the existing proven SSR transport, while keeping each
        # account's own proxy. Persisted pool fingerprints are not rewritten.
        impersonate=_FETCH_IMPERSONATE,
        proxy=fingerprint.get('proxy_url'),
    )
    try:
        for name, value in cookies.items():
            session.cookies.set(name, value, domain='chatgpt.com', path='/')
        # Ask upstream to render Chinese before caching: changing only the
        # client bootstrap leaves English SSR visible until hydration.
        session.cookies.set('oai-locale', 'zh-CN', domain='chatgpt.com', path='/')
        locale_headers = {'User-Agent': _FETCH_UA, 'Accept-Language': 'zh-CN,zh;q=0.9',
                          'oai-language': 'zh-CN'}
        # 刻意**不带** NextAuth 的续期形状（``?refresh=true``）。
        #
        # 那个参数是给带 refresh_token 的浏览器会话用的。号池里的凭据是抓取来的
        # ``__Secure-next-auth.session-token`` cookie，没有可续期的 refresh_token，
        # 于是上游一律以 ``{"error": ...}`` 回答 —— 2026-09-14 对生产库实测：同一个
        # **完全有效**的会话 cookie，带 ``?refresh=true`` 100% 失败
        # （``Website session renewal failed``，三条 pro 全中，plus 的归档 cookie 同样中），
        # 不带则 200 并返回新签发的 accessToken。也就是说这个参数只带来失败、不带来新鲜度：
        # 普通 GET ``/api/auth/session`` 本来就会签发新的 accessToken。
        #
        # 缓存旁路由 ``get_frontend_template`` 的 ``force`` 负责，与上游参数无关；
        # 所以 ``refresh`` 语义不需要在这里出现。
        #
        # 后果曾经很重：``verified_access_token`` 在缓存 accessToken 过期时会带
        # ``refresh=True``，而浏览器也会自己请求 ``/api/auth/session?refresh=true``；
        # 两者都会把一次「凭据完全正常」的刷新变成 503。
        response = None
        for attempt in range(CHALLENGE_RETRIES):
            response = session.get('https://chatgpt.com/api/auth/session',
                                   headers=locale_headers, timeout=30)
            # 判据与重试预算统一在 utils.upstream_challenge：这里原先只认
            # ``cf-mitigated: challenge``，而 chatgpt/refreshToken.py 认无头 HTML 且不重试
            # —— 同一个上游语义两套判据，改一处忘另一处就是回归源。
            if not is_bot_challenge(response.status_code,
                                    response.headers.get('content-type', ''),
                                    response.text, response.headers):
                break
            if attempt + 1 < CHALLENGE_RETRIES:
                time.sleep(CHALLENGE_BACKOFF_SECONDS)
        if response.status_code != 200:
            from chatgpt.refreshToken import _retry_after
            challenge = is_bot_challenge(response.status_code, response.headers.get('content-type', ''),
                                         response.text, response.headers)
            state = 'reauth_required' if response.status_code in (401, 403) and not challenge else 'retry_wait'
            raise FrontendSessionError('Website authentication failed', maintenance_state=state,
                                       retry_after=_retry_after(response))
        auth = response.json()
        if auth.get('error'):
            raise FrontendSessionError('Website session renewal failed', maintenance_state='reauth_required')
        if _account_id(auth.get('accessToken', '')) != account_id or auth.get('account', {}).get('id') != account_id:
            raise FrontendSessionError('Website session does not match the bound account',
                                       maintenance_state='reauth_required')
        if not _access_token_current(auth.get('accessToken', '')):
            raise FrontendSessionError('Website access token has expired or invalid expiry')
        if credential_commit is not None:
            credential_commit(auth, dict(session.cookies.items()))
        # Select Chat before the upstream app renders its shell. Browser-only
        # cookies arrive too late when the account defaults to the Work app.
        session.cookies.set('oai-chat-surface-mode', 'chatgpt', domain='chatgpt.com', path='/')
        session.cookies.set('oai-chat-surface-mode-chat-override-expires-at',
                            str(int(time.time() * 1000) + 14400000),
                            domain='chatgpt.com', path='/')
        response = session.get('https://chatgpt.com/',
                               headers={**locale_headers, 'ChatGPT-Account-Id': account_id}, timeout=30)
        if response.status_code != 200:
            raise FrontendSessionError('Official frontend is unavailable')
        match = _BOOTSTRAP.search(response.text)
        bootstrap = json.loads(match.group(1)) if match else {}
        merged = 'auth' in bootstrap and 'homeModePreferences' in bootstrap and 'entryContext' not in bootstrap
        if merged:
            # The upstream routing manifest explicitly keeps this authenticated
            # path in Classic. Use this same account's shell, never another
            # account's cached template or feature configuration.
            response = session.get('https://chatgpt.com/gpts/mine',
                                   headers={**locale_headers, 'ChatGPT-Account-Id': account_id}, timeout=30)
            if response.status_code != 200:
                raise FrontendSessionError('Classic Chat frontend is unavailable')
            match = _BOOTSTRAP.search(response.text)
            bootstrap = json.loads(match.group(1)) if match else {}
            if 'entryContext' not in bootstrap:
                raise FrontendSessionError('Classic Chat frontend cannot be identified')
        source = bootstrap.get('session') or {}
        if source.get('error'):
            raise FrontendSessionError('Website session renewal failed')
        if (bootstrap.get('authStatus') != 'logged_in'
                or source.get('account', {}).get('id') != account_id
                or _account_id(source.get('accessToken', '')) != account_id):
            raise FrontendSessionError('Official frontend is not authenticated for this account')
        if (source.get('user') or {}).get('id') != (auth.get('user') or {}).get('id'):
            raise FrontendSessionError('Official frontend user does not match the website session')
        if not _access_token_current(source.get('accessToken', '')):
            raise FrontendSessionError('Website access token has expired or invalid expiry')
        # 账号持有者的显示名只活在这份 SSR 标记里（邮箱 / account_id / workspace
        # 都实测不存在）。在这里擦掉，缓存里就不会再留一份真名。
        html = response.text
        if merged:
            from gateway.classic_frontend import chat_landing
            html = chat_landing(html)
        html, scrubbed = _scrub_owner_identity(html, source)
        if scrubbed:
            logger.info('[frontend_sync] owner identity scrubbed before caching')
        return {'html': html, 'session': source, 'cookies': dict(session.cookies.items())}
    except FrontendSessionError:
        raise
    except Exception as exc:
        # HTTP library exceptions may contain proxies or cookies; never expose them.
        logger.warning(f'[frontend_sync] transport failed account={hashlib.sha256(account_id.encode()).hexdigest()[:12]} '
                       f'kind={type(exc).__name__} curl_code={getattr(exc, "code", 0)}')
        raise FrontendSessionError('Could not load this account website session') from None
    finally:
        session.close()


def invalidate_frontend_cache():
    _template_cache.clear()
    _static_shell_cache.clear()
    # Running HTTP calls may finish, but must no longer publish their results.
    _inflight.clear()


def get_cached_frontend(req_token, access_token):
    key = hashlib.sha256(req_token.encode()).hexdigest()
    entry = _template_cache.get(key)
    if entry and entry.get('stable_account_id'):
        from utils import store, credential_maintenance as maintenance
        current = store.get_account_snapshot(account_id=entry['stable_account_id'])
        if (not current or current['token'] != req_token
                or current['credential_version'] != entry['credential_version']
                or maintenance._fingerprint(maintenance.bundle_for(current)) != entry['credential_fingerprint']):
            return None
    if (entry and entry['account_id'] == _account_id(access_token)
            and time.monotonic() - entry['at'] < TEMPLATE_TTL):
        return copy.deepcopy(entry)
    return None


# --- 后台预热 -----------------------------------------------------------------
#
# 为什么要预热：模板只在该用户**自己的请求打到它**时才会刷新，因此任何闲置超过
# TEMPLATE_TTL（60s）的用户回来都要付一次冷取回源的代价 —— 经代理拉 ~550KB 官方
# HTML，2026-09-13 实测 3.54s，而命中缓存只要 0.02s。用户感受到的「加载慢」就是它。
#
# 刻意**不**用「拉长 TTL」来解决：模块 docstring 写明动态状态 60 秒过期，把过期
# 的 HTML 继续下发是拿正确性换速度。预热保留 60s 新鲜度语义不变，只是把「谁来付
# 这一次回源」从用户挪到后台：用户在条目仍然新鲜时命中，永远不会等。
_PREWARM_AFTER_SECONDS = 35          # TTL 60s；配合10s tick，给回源留至少15s余量
_PREWARM_IDLE_CUTOFF_SECONDS = 1800  # 30 分钟没人用的条目不再替他打上游
_PREWARM_MAX_PER_TICK = 4            # 单次预热的回源上限，避免一轮打爆上游
_PREWARM_JITTER_SECONDS = 3.0        # 每个有界 worker 的随机错峰，最多两个同时回源


def _touch(key):
    """标记条目仍在使用（预热只照顾近期活跃的 Seed）。"""
    entry = _template_cache.get(key)
    if entry is not None:
        entry['last_used'] = time.monotonic()


def _current_fingerprint(entry):
    """Retain the browser identity, but never retain a retired routing decision."""
    from chatgpt.fp import get_fp
    fingerprint = dict(entry.get('fingerprint') or {})
    current_proxy = get_fp(entry['req_token']).get('proxy_url')
    if fingerprint.get('proxy_url') != current_proxy:
        fingerprint['proxy_url'] = current_proxy
    return fingerprint


async def warm_cached_frontends(max_per_tick=_PREWARM_MAX_PER_TICK):
    """把即将过期的模板在后台提前刷掉；返回 ``{considered, warmed, failed}``。

    只碰**已缓存**的条目：预热不负责建缓存（没有条目的 Seed 就是没有活跃用户，
    替他回源既是无谓成本也是多余的上游信号）。失败逐条吞掉并计数 —— 一个账号的
    官网会话出问题不该让整轮预热停摆，下一次 tick 会再试。
    """
    now = time.monotonic()
    candidates = []
    seen_accounts = set()
    for key, entry in list(_template_cache.items()):
        if not entry.get('req_token') or not (entry.get('session') or {}).get('accessToken'):
            continue
        age = now - entry.get('at', 0)
        if age < _PREWARM_AFTER_SECONDS:
            continue
        if now - entry.get('last_used', 0) > _PREWARM_IDLE_CUTOFF_SECONDS:
            continue
        stable_id = entry.get('stable_account_id')
        if stable_id:
            if stable_id in seen_accounts:
                continue
            seen_accounts.add(stable_id)
        candidates.append((entry.get('at', 0), key, entry))
    # Oldest unattempted/due accounts first. A failing account must not occupy
    # every tick; attempts advance its place without pretending it was refreshed.
    candidates.sort(key=lambda item: (max(item[0], item[2].get('prewarm_attempt_at', float('-inf'))),
                                      -item[2].get('last_used', 0)))
    pending = iter(candidates[:max(0, max_per_tick)])
    warmed = failed = 0

    async def worker():
        nonlocal warmed, failed
        for _at, key, entry in pending:
            access_token = (entry.get('session') or {}).get('accessToken', '')
            if not access_token or _template_cache.get(key) is not entry:
                continue
            # Another worker/request may have refreshed or retired the entry.
            if time.monotonic() - entry.get('at', 0) < _PREWARM_AFTER_SECONDS:
                continue
            entry['prewarm_attempt_at'] = time.monotonic()
            await asyncio.sleep(random.uniform(0.0, _PREWARM_JITTER_SECONDS))
            if _template_cache.get(key) is not entry:
                continue
            try:
                await get_frontend_template(
                    entry['req_token'], access_token, _current_fingerprint(entry),
                    prewarm=True)
                warmed += 1
            except Exception as e:
                failed += 1
                logger.warning(f"[frontend_sync] prewarm failed kind={type(e).__name__}")

    # Existing get_frontend_template singleflight still coalesces each account.
    # Two workers allow healthy accounts to progress while one upstream is slow.
    await asyncio.gather(*(worker() for _ in range(2)))
    return {'considered': len(candidates), 'warmed': warmed, 'failed': failed}


def get_session_cookie(req_token, access_token):
    """Only return cookies of an already verified, current account context."""
    entry = get_cached_frontend(req_token, access_token)
    return entry['cookies'] if entry else {}


def current_frontend_request(started, req_token, access_token):
    """Continue the same authorized request when token verification rotated ST."""
    if started is not None:
        from utils import store, credential_maintenance as maintenance
        current = store.get_account_snapshot(account_id=started['account_id'])
        if current is None:
            raise FrontendSessionError('Website account is no longer available')
        if current['token'] != req_token:
            return current['token'], maintenance.bundle_for(current).get('access_token', '')
    return req_token, access_token


def refreshed_frontend_context(started, req_token, access_token):
    """Resolve this in-flight request's stable account after its own rotation.

    The caller captures ``started`` before authentication. Retired credentials
    alone never gain an alias to the newly published credential or cookie jar.
    """
    if started is not None:
        from utils import store, credential_maintenance as maintenance
        current = store.get_account_snapshot(account_id=started['account_id'])
        if current is None:
            return None
        return get_cached_frontend(current['token'], maintenance.bundle_for(current).get('access_token', ''))
    return get_cached_frontend(req_token, access_token)


async def get_frontend_context(req_token, access_token, fingerprint, *, refresh=False):
    """Fetch once and return the verified context published for this account."""
    from utils import store
    started = store.get_account_snapshot(token=req_token)
    await get_frontend_template(req_token, access_token, fingerprint, refresh=refresh)
    return refreshed_frontend_context(started, req_token, access_token)


async def refresh_cached_frontend(req_token, access_token, fingerprint, *, refresh=False):
    """Revalidate expired browser contexts; standalone bearer API clients stay standalone."""
    key = hashlib.sha256(req_token.encode()).hexdigest()
    if refresh or key in _template_cache:
        return await get_frontend_context(req_token, access_token, fingerprint, refresh=refresh)
    return get_cached_frontend(req_token, access_token)


async def verified_access_token(req_token):
    """Reuse the page's account authentication in every chat/metadata path."""
    key = hashlib.sha256(req_token.encode()).hexdigest()
    entry = _template_cache.get(key)
    if entry is None:
        return None
    access_token = entry['session']['accessToken']
    entry = await refresh_cached_frontend(
        req_token, access_token, _current_fingerprint(entry),
        refresh=not _access_token_current(access_token))
    if entry is None:
        raise FrontendSessionError('Website session needs revalidation')
    access_token = entry['session']['accessToken']
    if not _access_token_current(access_token):
        raise FrontendSessionError('Website access token has expired')
    return access_token


@timed("frontend")
async def get_frontend_template(req_token, access_token, fingerprint, *, refresh=False,
                                prewarm=False):
    """取回（或复用）该账号的官网前端上下文。

    两个刷新开关刻意分开：

      - ``refresh``      ：用户请求触发的强制重取。它**只表示绕过本地缓存**，绝不把
        续期形状带给上游 —— 抓来的 session cookie 没有 refresh_token 可续，带上
        ``?refresh=true`` 会让上游对一个完全有效的 cookie 100% 返回 error；而普通
        GET 本来就会换出新的 accessToken，那个参数只买到失败。
      - ``prewarm``      ：后台预热触发的重取。它需要**真的回源**（否则 45s 时缓存还
        新鲜、调用等于空转），但不该每分钟替每个活跃账号向上游要一次续期 ——
        那比自然流量的形状规律得多，本身就是风控信号。故预热走普通 GET。

    缓存命中判定看两者之和（``force``）：任一为真都必须回源。
    """
    force = refresh or prewarm
    account_id = _account_id(access_token)
    if not account_id:
        raise FrontendSessionError('Bound account identity is unavailable')
    key = hashlib.sha256(req_token.encode()).hexdigest()
    try:
        cookies = _credentials(req_token, account_id)
    except FrontendSessionError:
        if key in _template_cache:
            _template_cache[key]['at'] = float('-inf')
        raise
    context_hash = hashlib.sha256(json.dumps(
        [cookies, fingerprint, account_id], sort_keys=True).encode()).hexdigest()
    flight_key = (asyncio.get_running_loop(), key, context_hash, refresh)
    # Ordinary reads join a running renewal; they must not supersede it with
    # an exchange that is allowed to return the old access token.
    renewal = _inflight.get((*flight_key[:3], True))
    if renewal is not None:
        return await asyncio.shield(renewal)
    cached = get_cached_frontend(req_token, access_token)
    if not force and cached and cached['context_hash'] == context_hash:
        # 记下「这个条目还有人用」。后台预热只照顾近期活跃的条目：一个几小时没人的
        # Seed 不值得持续替他打上游（那既是无谓成本，也是多余的风控信号）。
        _touch(key)
        return cached['html']
    previous_context = _template_cache.get(key)
    if previous_context and previous_context['context_hash'] == context_hash:
        # Keep the verified website's device and rotated session across TTL
        # refreshes. A changed credential, workspace or proxy starts a new jar.
        cookies = dict(previous_context['cookies'])
    task = _inflight.get(flight_key)
    if task is None:
        for previous in list(_inflight):
            if previous[:2] == flight_key[:2]:
                _inflight.pop(previous)
        async def load():
            from utils import credential_maintenance as maintenance, store
            from chatgpt import refreshToken
            lease, committed, pending_patch = None, None, None
            try:
                durable = store.get_account_snapshot(token=req_token)
                if durable is not None:
                    lease = maintenance.acquire(req_token, 'st')
                    if lease is None:
                        raise FrontendSessionError('Website credential maintenance deferred')
                    maintenance.submitted(lease)

                    def commit_auth(auth, returned_cookies):
                        nonlocal pending_patch
                        old_cookie = lease.bundle.get('session_token', '').removeprefix('sess-')
                        response = type('CookieResponse', (), {'cookies': returned_cookies})()
                        rotated = refreshToken._extract_rotated_cookie(response, old_cookie)
                        patch = {'access_token': auth['accessToken'],
                                 'expires_at': refreshToken._decode_jwt_exp(auth['accessToken'])}
                        if rotated:
                            patch['session_token'] = 'sess-' + rotated
                        pending_patch = patch

                    result = await run_in_threadpool(
                        _fetch_official_html_sync, cookies, account_id, fingerprint, commit_auth)
                    # Root HTML can also rotate its cookie; keep the final jar.
                    commit_auth(result['session'], result['cookies'])
                    committed = maintenance.succeed(lease, pending_patch)
                    current = store.get_account_snapshot(account_id=durable['account_id'])
                    if (committed is None or current is None
                            or current['credential_version'] != committed['credential_version']
                            or maintenance.bundle_for(current) != maintenance.bundle_for(committed)):
                        raise FrontendSessionError('Website credential changed during authentication')
                    result.update(stable_account_id=current['account_id'],
                                  credential_version=current['credential_version'],
                                  credential_fingerprint=maintenance._fingerprint(maintenance.bundle_for(current)))
                else:
                    result = await run_in_threadpool(
                        _fetch_official_html_sync, cookies, account_id, fingerprint)
            except Exception as exc:
                logger.warning(f'[frontend_sync] preparation failed account={key[:12]} kind={type(exc).__name__}')
                # Preserve a valid auth response even if the following HTML GET
                # failed; otherwise a rotated ST would be lost on that path.
                if lease is not None and committed is None and pending_patch is not None:
                    try:
                        committed = maintenance.succeed(lease, pending_patch)
                    except (maintenance.MaintenanceUnavailable, store.StoreError):
                        pass
                if lease is not None and committed is None:
                    maintenance.fail(lease, getattr(exc, 'maintenance_state', 'retry_wait'),
                                     'frontend_renewal_unavailable', retry_after=getattr(exc, 'retry_after', 0))
                # 只有**失败**的重取才作废条目：失败必须留下可重取的空位，
                # 成功不能。原先在回源**之前**就把 at 打成 -inf，等于让同一个
                # 账号的并发请求互相把对方的新鲜条目判成过期，于是每个都去回源、
                # 又互相作废 —— 这正是 2026-09-14 生产上 pro 账号 503 的一半来源。
                if key in _template_cache:
                    _template_cache[key]['at'] = float('-inf')
                raise FrontendSessionError('Website credential maintenance unavailable') from None
            if _inflight.get(flight_key) is not asyncio.current_task():
                # 同一个账号的另一个请求带着更新的上下文（指纹被 antiban 扩写、
                # 或凭据轮换）先跑完了 —— 它赢。我们这份不发布，但也没有理由让
                # 调用方 503：它要的是「这个账号能用的页面」，赢家正好就是。
                winner = get_cached_frontend(req_token, access_token)
                if winner is None:
                    # 缓存被显式清空（``invalidate_frontend_cache``）：确实没有可交付的上下文。
                    raise FrontendSessionError('Website context changed during authentication')
                return winner['html']
            build_key = _build_key(result['html'])
            static_shell = _static_shell_cache.setdefault(build_key, _static_shell(result['html']))
            published_token = committed['token'] if committed is not None else req_token
            published_hash = context_hash
            if committed is not None:
                # Hash the persisted source credential, not the pre-rotation ST
                # nor the full returned jar (which also contains device cookies).
                published_hash = hashlib.sha256(json.dumps(
                    [_credentials(published_token, account_id), fingerprint, account_id],
                    sort_keys=True).encode()).hexdigest()
            result.update(account_id=account_id, at=time.monotonic(), context_hash=published_hash,
                          revision=hashlib.sha256(result['html'].encode()).hexdigest(),
                          fingerprint=dict(fingerprint), build_key=build_key,
                          static_shell=static_shell)
            # 原始 Seed 一并留在条目里，供后台预热重建同一个键（``_credentials`` 需要
            # 它来区分 sess- 与账号档案两条凭据路径）。它本来就在内存里 —— 同一个条目
            # 已经存了这个账号的 accessToken 与整包 cookies，多存一个不改变暴露面。
            # 淘汰时按 ``at`` 最旧优先（下面那行），不会因此多留一个凭据。
            result['req_token'] = published_token
            result['last_used'] = (previous_context.get('last_used', time.monotonic())
                                   if prewarm and previous_context else time.monotonic())
            if len(_template_cache) >= 128:
                oldest = min(_template_cache, key=lambda k: _template_cache[k]['at'])
                _template_cache.pop(oldest)
            if committed is not None:
                for old_key, old_entry in list(_template_cache.items()):
                    if old_entry.get('stable_account_id') == committed['account_id']:
                        _template_cache.pop(old_key, None)
            current_key = hashlib.sha256(published_token.encode()).hexdigest()
            _template_cache[current_key] = result
            return result['html']

        task = asyncio.create_task(load())
        _inflight[flight_key] = task
        def finished(done):
            if _inflight.get(flight_key) is done:
                _inflight.pop(flight_key, None)
            if not done.cancelled():
                done.exception()  # also observe failure if every waiter disconnected
        task.add_done_callback(finished)
    return await asyncio.shield(task)
