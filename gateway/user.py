"""用户侧注册/登录/账号（Stage 1：把「运营者发 seed」改为「用户自注册 → 拿 seed → 绑档位」）。

复用 orchestrator 的 session + CSRF 模式，但作用域是「真实用户」而非「运营者」：

  - 密码用 PBKDF2 加盐哈希落库（不存明文）。
  - 注册即生成 seed，落到 ``globals.seed_map`` + ``store.user_auth``；
    并发放 Plus 免费试用一小时（``utils.trials``）。正式产品不提供 Free 档。
  - 登录后跳 ``/?token=<seed>`` 直接进聊天，全程无运营者介入。
  - 邮箱验证若缺 SMTP 资源 → 占位（``require_email_verification`` 默认 False，跳过验证）。

路由命名与既有 ``/login``（seed 表单）错开，避免冲突：``/register``、``/signin``、
``/signout``、``/account``。
"""
import hmac
import hashlib
import base64
import json
import secrets as pysecrets
import sqlite3
import time
from typing import Optional
from urllib.parse import urlencode, urlsplit, parse_qsl

from fastapi import HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app import app, templates
import utils.account_security as account_security
import utils.client_ip as client_ip
import utils.configs as configs
import utils.entitlements as entitlements
import utils.turnstile as turnstile
import utils.globals as globals
import utils.mailer as mailer
import utils.ratelimit as ratelimit
import utils.store as store
import utils.trials as trials
import utils.user_csrf as user_csrf
from utils.Logger import logger
from utils.tiers import get_tier

_PBKDF2_ITERATIONS = 100_000

# 密码长度上限。下限一直是 8，上限此前**没有**：一个几 MB 的「密码」会被原样喂进
# PBKDF2，是白送出去的 CPU 消耗入口。128 位对任何真实口令都够用（Django 用 128，
# bcrypt 的 72 是算法本身的截断限制，不是这里的理由）。
_MAX_PASSWORD_LEN = 128
# SMTP 的路径长度上限（RFC 5321 的 254）。超长邮箱同样只会在投递时失败。
_MAX_EMAIL_LEN = 254

# 未配置 USER_SESSION_SECRET 时用进程内随机密钥（重启后会话失效，dev/test 可接受）。
_session_secret = configs.user_session_secret or pysecrets.token_hex(32)
if not configs.user_session_secret:
    logger.warning("[user] USER_SESSION_SECRET 未配置，使用进程内随机密钥（重启会话失效）")



def purge_deleted_accounts(now: Optional[int] = None) -> int:
    """Publish committed deletions to caches so periodic persistence cannot revive them."""
    from utils import usage

    with globals._user_cache_lock, usage._lock:
        purged = []
        count = store.purge_due_deletions(now=now, purged_records=purged)
        for receipt in purged:
            globals._deleted_user_seeds.add(receipt['seed'])
            usage.discard_seed(receipt['seed'])
            cached = globals.seed_map.pop(receipt['seed'], None)
            ids = set(receipt['conversation_ids'])
            if isinstance(cached, dict):
                ids.update(cached.get('conversations') or [])
            for conversation_id in ids:
                globals.conversation_map.pop(conversation_id, None)
        return count


# --------------------------------------------------------------------------- crypto

def hash_password(password: str) -> str:
    salt = pysecrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters)
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def _sign(data: str) -> str:
    return hmac.new(_session_secret.encode("utf-8"), data.encode("utf-8"), hashlib.sha256).hexdigest()


def _pw_version(email: str) -> int:
    """该账号当前密码版本；查不到按初始版本 1（与 store 的默认值一致）。"""
    row = store.get_user_auth(email) or {}
    try:
        return int(row.get("pw_version") or 1)
    except (TypeError, ValueError):
        return 1


def _issue_session(email: str, pw_version: Optional[int] = None,
                   sid: Optional[str] = None) -> str:
    """自签名会话 token（stdlib HMAC，无 itsdangerous 依赖）。**纯函数：不查库、不写库。**

    payload 带 ``pwv``（密码版本）：改密 / 重置密码会把库里的版本 +1，于是此前签发的
    所有 token 全部对不上号 —— 这就是「改了密码，别的设备被踢下线」的实现。
    没有它的话，token 一旦泄漏就在有效期内无法挽回，改密码也救不了。

    ``sid`` 是**会话表**里的行号（设备列表与逐个下线用）。它是可选的，且必须可选：
    加表之前签发的 token 没有这个字段，它们得继续能用（判据见 :func:`_session_payload`），
    新会话必须先持久化 sid；写失败拒绝登录，不能签发无法逐设备吊销的会话。
    """
    pwv = _pw_version(email) if pw_version is None else int(pw_version)
    payload = {
        "email": email,
        "pwv": pwv,
        "exp": int(time.time()) + configs.user_session_max_age,
    }
    if sid:
        payload["sid"] = sid
    data = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{data}.{_sign(data)}"


def _session_payload(token: str) -> Optional[dict]:
    """校验签名的 token → payload；无效返回 None。

    只做「签名对不对、过没过期」这类无需查库的校验。``pwv`` 与会话行的比对留给
    :func:`_current_email`，因为那里本来就要查一次 user_auth（零额外开销）。
    """
    try:
        data, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(_sign(data), sig):
            return None
        pad = "=" * (-len(data) % 4)
        payload = json.loads(base64.urlsafe_b64decode(data + pad).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        if not payload.get("email"):
            return None
        return payload
    except Exception:
        return None


def _verify_session(token: str):
    """校验会话 token，返回 ``(email, pwv)``；无效返回 ``(None, 0)``。

    保留这个二元返回是刻意的：调用点（含测试）都在按它解包。需要 ``sid`` 的地方用
    :func:`_session_payload`，不要在这里加第三个返回值 —— 缺 sid 的是合法 token，
    把它表达成「多一个 None」会诱导调用方去判断一个不该判断的东西。
    """
    payload = _session_payload(token)
    if not payload:
        return None, 0
    # 缺 pwv 的是加会话表之前签发的旧 token：按初始版本 1 认，避免升级瞬间把所有在线
    # 用户踢下线；它们最长 8 小时（user_session_max_age）内自然消亡。
    return payload.get("email"), int(payload.get("pwv", 1) or 1)


def _valid_email(email: str) -> bool:
    """邮箱是否可受理。

    判据以前只是「含 ``@`` 且 ``@`` 之后含 ``.``」—— 于是 ``@example.com``、
    ``a@b.``、``a@.`` 全都算合法。这些账号建出来之后**永久收不到重置邮件**：
    找回密码是唯一的自救路径（登录限流把账号桶灌满时也靠它），受理一个收不到信的
    邮箱等于建了一个锁死且不可恢复的账号，而用户当时看到的是「注册成功」。

    所以这里收紧到「有本地部分、有域名、域名至少两段、TLD 至少 2 个字符」。
    不做完整的 RFC 5322 校验 —— 真正的判据是「能不能收到信」，那只有投递才知道；
    这里只挡掉确定不可投递的形状，以及超长输入（SMTP 的路径长度上限）。
    """
    if not email or len(email) > _MAX_EMAIL_LEN:
        return False
    if any(ch.isspace() for ch in email):
        return False
    if email.count("@") != 1:
        return False
    local, _, domain = email.partition("@")
    if not local or not domain:
        return False
    labels = domain.split(".")
    # 至少两段（example.com），且没有空标签（a@b. / a@.com / a@b..com）
    if len(labels) < 2 or any(not label for label in labels):
        return False
    tld = labels[-1]
    # 单字符 TLD 不存在，是 ``a@b.c`` 这类拼写错误的典型形状
    if len(tld) < 2:
        return False
    # 标签不能以连字符开头或结尾（punycode 的 ``xn--`` 前缀合法，故不禁止连字符本身）
    for label in labels:
        if label.startswith("-") or label.endswith("-"):
            return False
    return True


def _dev_link(path: str) -> str:
    """本地开发用的「链接直接显示在页面上」，仅在 ``USER_DEBUG_LINKS`` 显式打开时返回。

    以前的条件是「SMTP 没配就显示」—— 那等于把重置链接的发放条件交给运维状态：
    SMTP 一旦配错或挂掉，任何人在 /forgot-password 填一个已注册邮箱，就能在返回页面上
    直接读到那个账号的重置链接，无需碰邮箱即可接管账号。开关必须是显式的、与 SMTP 无关的。
    """
    return path if configs.user_debug_links else ""


def _is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


def _client_ip(request: Request) -> str:
    """限流用的客户端 IP。

    实现在 :mod:`utils.client_ip` —— 与后台 IP 白名单共用同一套解析，理由（XFF 只能
    从右往左剥、只有声明过的反代才可信）见那个模块的 docstring。保留同名薄封装是为了
    让调用点保持可读，判定本身只有一份。
    """
    return client_ip.client_ip(request)


async def _turnstile_check(request: Request, token: str) -> tuple:
    """注册/登录的人机校验。实现在 :mod:`utils.turnstile`，与后台登录页共用。"""
    return await turnstile.verify(request, token)


def _turnstile_ctx() -> dict:
    """注册页模板上下文里的 Turnstile site key（未启用则为空串）。"""
    return turnstile.context()


# ------------------------------------------------------------------------ session

# 会话「被下线」与「本来就没登录」要能区分开：前者必须给用户一句解释，否则那台设备
# 只是莫名其妙跳回登录页，看起来像 bug 而不像安全措施。
REVOKED_DETAIL = "登录状态已失效，请重新登录"
# 跳登录页时带上它，模板据此显示原因（值进 URL，保持 ASCII 短标记）
REVOKED_QUERY = "reason=pw_changed"

# 「这台设备被用户在会话列表里下线了」是第三种情况，和「改了密码」不是一回事：
# 前者的正确处置是「如果这不是你干的，立刻改密码」，后者是「用新密码重登」。
SESSION_REVOKED_DETAIL = "该设备的登录状态已被下线"
SESSION_REVOKED_QUERY = "reason=signed_out"

# 被封禁 / 冻结的账号是**另一回事**：不是「你的会话过期了」，而是「这个账号不能用了」。
# 两者混用会让被封的人去改密码重试，然后反复撞在同一堵墙上。
DISABLED_DETAIL = "账号已被停用"
DISABLED_QUERY = "reason=disabled"

# 注销中的账号同理：它既不是「被停用」也不是「密码变了」，处置方式只有一条 ——
# 用注销确认邮件里的链接撤销。混用会让用户去走找回密码，然后白跑一趟。
DELETION_DETAIL = "账号已申请注销"
DELETION_QUERY = "reason=deletion"

# 这些 user_auth.status 值视为「登录态一律无效」。封禁走的是会话吊销（bump_pw_version）
# 这条既有合同，但库里 status 与 cookie 版本是两份状态：万一 bump 失败或有人手工改库，
# 这里再挡一道，方向是 fail-closed（宁可把一个状态异常的账号挡在门外，也不放进来）。
#
# **只有 banned**：`frozen` 属于 Seed 绑定的到期状态（见 utils/seed_lifecycle），
# 它冻结的是绑定而不是账号 —— 订阅过期的用户必须还能登录并续费，把他一并锁在门外
# 等于让「续费」这个唯一的恢复路径不可达。两者不是一回事，所以不合并。
_REVOKED_STATUSES = frozenset({"banned"})

# 注销中：同样是「不能登录」，但原因与出口都不同（撤销注销走邮件里的 token）。
_PENDING_DELETION_STATUS = "pending_deletion"

# 登录与页面校验一律拦下的状态。两个集合分开定义、这里合并使用，是为了让
# :func:`account_is_disabled`（回答「能不能靠证明邮箱所有权自己恢复」）覆盖全部拦下面。
_LOGIN_BLOCKED_STATUSES = _REVOKED_STATUSES | {_PENDING_DELETION_STATUS}


def _status_of(row: dict) -> str:
    return (row.get("status") or "active").strip().lower()


def _blocked_reason(row: dict) -> Optional[str]:
    """账号被拦下时对应的 detail；没被拦返回 None。"""
    status = _status_of(row)
    if status == _PENDING_DELETION_STATUS:
        return DELETION_DETAIL
    if status in _REVOKED_STATUSES:
        return DISABLED_DETAIL
    return None


def revoke_user_sessions(email: str) -> int:
    """吊销该账号此前签发的**全部** web 会话，返回新的密码版本号。

    实现仍是既有的 ``store.bump_pw_version``：会话 token 里带 ``pwv``，版本一变，
    所有旧 token 在 :func:`_current_email` 里都对不上号。这是**一次性吊销**，
    封禁与改密都复用同一条路径。

    会话表（``store.user_sessions``）是叠加在这条路径上的**第二件事**，不是替代：
    它记录「有哪几台设备、分别什么时候被下线」，并在 ``bump_pw_version`` 里被一起标成
    已下线。两条机制的分工是「能不能进来」与「看得见哪台在进来」——
    前者由版本号决定，后者由表决定。逐个下线（:func:`revoke_session`）只动表，
    因为它的语义是「踢掉这一台」，而不是「作废这个密码」。

    ``StoreError`` 向上抛：吊销失败必须让调用方知道，绝不能报「已封禁」而实际上
    对方手里的 cookie 还能用。
    """
    return store.bump_pw_version(email)


# 页面侧登录失败时的落点。API 侧抛 401（JSON），页面侧必须跳转 —— 浏览器拿到一屏
# ``{"detail":"未登录"}`` 既没有解释也没有出口。
_SIGNIN = "/signin"

_BLOCKED_QUERIES = {
    REVOKED_DETAIL: REVOKED_QUERY,
    SESSION_REVOKED_DETAIL: SESSION_REVOKED_QUERY,
    DISABLED_DETAIL: DISABLED_QUERY,
    DELETION_DETAIL: DELETION_QUERY,
}


def _safe_return_target(value: str) -> str:
    """Preserve only product-page destinations and non-secret query fields."""
    if (not isinstance(value, str) or not value.startswith("/") or value.startswith("//")
            or len(value) > 2048 or "\\" in value or any(ord(c) < 32 for c in value)):
        return ""
    parts = urlsplit(value)
    allowed = {"/settings", "/account", "/dashboard", "/store", "/checkout",
               "/subscriptions", "/wallet", "/usage", "/notifications", "/announcements", "/benefits", "/help", "/payment/result"}
    order_page = parts.path.startswith("/orders/") and all(
        c.isascii() and (c.isalnum() or c in "-_") for c in parts.path[len("/orders/"):])
    if parts.scheme or parts.netloc or not value.startswith("/") or not (parts.path in allowed or order_page):
        return ""
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query)
                       if k in {"plan", "order", "order_id", "page", "tab"} or (parts.path == "/benefits" and k in {"code", "campaign_id"})])
    return parts.path + ("?" + query if query else "")


def page_auth(request: Request):
    """页面侧登录校验，返回 ``(email, redirect)``：一个为真另一个必为 None。

    API 侧直接用 :func:`_current_email`（抛 401），页面侧要跳转，二者语义不同。

    失败时顺手把跳转也造好：会话是「因改密被吊销」「被用户自己下线」「账号被停用」
    还是「已申请注销」的，登录页要能说出原因 —— 被踢的那台设备若只是莫名跳回登录页，
    看起来像 bug 而不像安全措施生效。一次校验同时得出两者，避免为了拿原因再查一遍库。

    这份实现原来只长在 ``gateway.saas`` 里，于是 ``/account``（同为页面）漏在外面、
    会话过期时给浏览器回 JSON。页面侧的出口只有一条，就放在会话所在的这个模块里。
    """
    try:
        return _current_email(request), None
    except HTTPException as e:
        if e.status_code >= 500:
            raise
        query = _BLOCKED_QUERIES.get(e.detail or "")
        params = list(parse_qsl(query or ""))
        destination = _safe_return_target(request.url.path + ("?" + request.url.query if request.url.query else ""))
        if destination:
            params.append(("next", destination))
        target = _SIGNIN + ("?" + urlencode(params) if params else "")
        return None, RedirectResponse(url=target, status_code=303)


def _request_user_agent(request: Request) -> str:
    return (request.headers.get("user-agent") or "")[:512]


def _set_session_cookies(request: Request, response: Response, email: str,
                         pw_version: Optional[int] = None) -> None:
    """下发会话 + CSRF cookie，并把这台设备登记进会话表。

    ``pw_version`` 由刚做完改密的调用方显式传入：此时库里已经是新版本，但如果让
    ``_issue_session`` 自己再查一次，就多一次可以省掉的 DB 往返。

    会话行先写、token 后签；持久化失败返回 503，不签发无法逐设备吊销的会话。
    """
    sid = pysecrets.token_hex(16)
    if not store.create_user_session(
        sid, email, user_agent=_request_user_agent(request), ip=_client_ip(request)
    ):
        logger.error("[user] session persistence unavailable")
        raise HTTPException(status_code=503, detail="登录暂不可用，请稍后重试")
    token = _issue_session(email, pw_version, sid or None)
    csrf = pysecrets.token_hex(16)
    secure = _is_https(request)
    response.set_cookie(
        configs.user_session_cookie, token,
        # Payment providers return through a cross-site top-level GET.
        # Lax preserves that login; the separate CSRF cookie remains Strict.
        max_age=configs.user_session_max_age, httponly=True, samesite="lax",
        secure=secure, path="/",
    )
    response.set_cookie(
        configs.user_csrf_cookie, csrf,
        max_age=configs.user_session_max_age, httponly=False, samesite="strict",
        secure=secure, path="/",
    )


def _clear_session_cookies(response: Response) -> None:
    """清掉浏览器侧的全部登录态凭据（会话 / CSRF / 聊天镜像下发的 Seed）。

    三枚 cookie 一起清是有原因的：``token`` 那条 Seed cookie 本身就是「以该付费账号
    进入」的钥匙，有效期到 2099 且不是 HttpOnly（见 :func:`signout` 的注释）。
    把清理由一处收口，是为了让「退出登录」和「注销账号」不会各自漏掉其中一枚。
    """
    response.delete_cookie(configs.user_session_cookie, path="/")
    response.delete_cookie(configs.user_csrf_cookie, path="/")
    response.delete_cookie("token", path="/")


def _session_id_of(request: Request) -> str:
    """本次请求所用 token 里的 sid；没有（加表之前的 token / 未登录）返回空串。"""
    token = request.cookies.get(configs.user_session_cookie) or ""
    payload = _session_payload(token) if token else None
    return (payload or {}).get("sid") or ""


def _current_email(request: Request) -> str:
    """校验会话，返回已登录用户 email；无效抛 401。

    三件事在这里一次做完，因为它们本来就要查同一行 ``user_auth``：

      1. 账号还在不在（不在 = 未登录）；
      2. 账号状态（注销中 / 停用：cookie 再新也不放行）；
      3. **密码版本**：改密 / 重置 / 封禁会把库里的版本 +1，旧 token 全部对不上号。
         这是加会话表之前就有的吊销机制，现在仍然由它承担「一次性全部失效」。

    第四件事是加表带来的：token 若带 ``sid``，对应会话行必须存在、属于同一账号、
    且未被下线。这三条缺一不可 —— 只比 sid 存在性的话，一张从别处拼来的
    ``(email, sid)`` 组合就能借用别人的会话行。

    拿不到 sid 的 token（加表之前签发的）跳过第四步：它们是合法的存量凭据，
    在 ``exp`` 到期前照常可用，这也是「加表不把在线用户踢下线」的实现。
    """
    token = request.cookies.get(configs.user_session_cookie) or ""
    payload = _session_payload(token) if token else None
    email = (payload or {}).get("email")
    if not email:
        raise HTTPException(status_code=401, detail="未登录")
    pwv = int((payload or {}).get("pwv", 1) or 1)
    sid = (payload or {}).get("sid") or ""

    try:
        row = store.get_user_auth(email, strict=True)
    except store.StoreError:
        raise HTTPException(503, '登录状态暂时无法验证，请稍后重试') from None
    if not row:
        raise HTTPException(status_code=401, detail="未登录")
    from utils import diagnostics
    diagnostics.bind(user_id=row.get('user_id', ''), identity_state='signed_website_session')
    blocked = _blocked_reason(row)
    if blocked:
        raise HTTPException(status_code=401, detail=blocked)
    if pwv != int(row.get("pw_version") or 1):
        # 该账号改过密码（或被封禁触发了同样的吊销）—— 这张 token 是之前签发的，已失效
        raise HTTPException(status_code=401, detail=REVOKED_DETAIL)

    if sid:
        try:
            session = store.get_user_session(sid, strict=True)
        except store.StoreError:
            raise HTTPException(503, '登录状态暂时无法验证，请稍后重试') from None
        if not session or session.get("email") != email or session.get("revoked_at"):
            # 已被下线 / 从未签发 / 行被清理 / 张冠李戴：一律 fail-closed
            raise HTTPException(status_code=401, detail=SESSION_REVOKED_DETAIL)
        # 「最后活跃」是展示字段，写失败不该影响这次请求
        store.touch_user_session(sid)
    diagnostics.bind(identity_state='authorized')
    diagnostics.event('website_identity_bound')
    return email


_NAVIGATION_PAGES = {"/dashboard", "/store", "/wallet", "/usage", "/benefits"}


def _navigation_scope(request: Request) -> str:
    """Opaque cache namespace; callers must already have authenticated the request."""
    from gateway.website_assets import NAVIGATION_VERSION
    token = request.cookies.get(configs.user_session_cookie) or ""
    if not token or not _session_payload(token):
        return ""
    return _sign("website-navigation:" + NAVIGATION_VERSION + ":" + token)


@app.get("/api/user/navigation-session")
async def navigation_session(request: Request):
    try:
        _current_email(request)
    except HTTPException as exc:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                            headers={"Cache-Control": "no-store"})
    return JSONResponse({"scope": _navigation_scope(request)},
                        headers={"Cache-Control": "no-store"})


def _render_with_csrf(request: Request, template: str, ctx: dict, status_code: int = 200):
    """渲染页面。

    CSRF 的注入（上下文里的 ``csrf_token`` 与响应上的 cookie）已经下沉到模板层
    （``utils.user_csrf.CsrfTemplates``，也就是 ``app.templates`` 本身）。本函数保留
    只是因为调用点多、签名顺手，它自己不再拼 token、也不再写 cookie —— 两条渲染
    路径合并成了一条，漏注入这件事从「记得写」变成了「不可能不写」。

    ``Cache-Control: no-store`` 也加在这里，理由与 CSRF 同源：**防的是同一类
    「下一个新页面又漏掉」**。登出只清 cookie，浏览器仍持有已经渲染过的页面快照
    （bfcache / history 回放），用户按一下后退就能重新看到自己的邮箱与 seed 链接 ——
    会话早就没了，页面上却写着。逐页加这个头等于把「哪些页面算登录态」交给每个人
    的记忆；加在唯一的渲染出口上，则任何走这条路的页面自动落进 no-store。

    这里只覆盖 ``gateway.user`` / ``gateway.saas`` 的页面。落地页（``/landing``、
    ``/try``）与镜像页（``/``）不走本函数：前者是公开页、没有登录态可泄漏，后者
    自己已经带了这个头（见 ``gateway.chatgpt._render_account_page``）。
    """
    if ctx.get('email') and status_code < 400:
        from utils import communications
        try:
            ctx = {**ctx, 'announcement_unread': communications.has_unread(ctx['email'])}
        except (OSError, sqlite3.Error, store.StoreError):
            # The optional badge must not prevent the error/help surface rendering.
            ctx = {**ctx, 'announcement_unread': False}
    navigation_scope = _navigation_scope(request) if request.url.path in _NAVIGATION_PAGES and status_code == 200 else ""
    response = templates.TemplateResponse(template, {**ctx, "request": request,
        "navigation_scope": navigation_scope}, status_code=status_code)
    if navigation_scope:
        response.headers["X-Navigation-Session"] = navigation_scope
    response.headers["Cache-Control"] = "no-store"
    if request.url.path == "/checkout":
        # Upgrade already-issued Strict cookies before leaving for payment.
        # Keep the signed token, device identity and original expiry unchanged.
        try:
            _current_email(request)
        except HTTPException as exc:
            if exc.status_code >= 500:
                raise
        else:
            token = request.cookies.get(configs.user_session_cookie) or ""
            payload = _session_payload(token)
            if payload:
                response.set_cookie(
                    configs.user_session_cookie, token,
                    max_age=max(0, int(payload["exp"]) - int(time.time())),
                    httponly=True, samesite="lax", secure=_is_https(request), path="/",
                )
    return response


def _verify_csrf(request: Request, form_token: str) -> None:
    """校验表单 CSRF；失败抛 :class:`utils.user_csrf.CsrfError`。

    校验与签发同在 :mod:`utils.user_csrf`：这两件事分家过一次（签发在渲染层、
    校验在各路由），正是那次分家让 /settings 与 /account 的表单提交必然 403。
    """
    user_csrf.verify(request, form_token)


async def csrf_error_page(request: Request, exc: user_csrf.CsrfError):
    """CSRF 失败时的响应：给浏览器中文错误页，给接口客户端 JSON。

    以前这里是一路冒泡到 FastAPI 默认处理器的 ``{"detail":"CSRF 校验失败"}``：用户点
    「退出登录」后屏幕上只剩一屏裸 JSON，既没有解释也没有出口，看起来像站点坏了。
    浏览器导航与表单提交都带 ``Accept: text/html``，因此按这个头分流；接口客户端看到
    的响应与改动前逐字一致。

    这个 handler 只挂在 :class:`user_csrf.CsrfError` 上，其余 403（反代、IP 白名单、
    支付边界）的响应口径一个字都没动。
    """
    if "text/html" not in request.headers.get("accept", ""):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return _render_with_csrf(request, "csrf_error.html", {"nav_active": ""}, status_code=403)


app.add_exception_handler(user_csrf.CsrfError, csrf_error_page)


def _login_redirect(request: Request, email: str, destination: str = "") -> RedirectResponse:
    """登录/注册后统一进入 Dashboard，由页面承载订阅空态或入口。"""
    resp = RedirectResponse(url=_safe_return_target(destination) or "/dashboard", status_code=303)
    _set_session_cookies(request, resp, email)
    return resp


# ------------------------------------------------------------------ 登录失败限流

_SIGNIN_IP_WINDOW = 3600

# 被限流时的统一文案。必须指路「忘记密码」：账号桶连正确密码也挡，若不给这句，
# 被别人恶意灌满桶的用户会以为自己被永久锁死，而其实邮箱那条路一直开着。
_THROTTLE_MSG = "登录尝试过于频繁，请稍后再试；或通过「忘记密码」用邮箱重置后立即登录"

# 账号不存在时也跑一次 PBKDF2 的靶子。不这么做的话「查无此人」立刻返回、
# 「有此人」要算 10 万轮哈希，两者的耗时差是一个免费的账号枚举接口。
_DUMMY_HASH = hash_password(pysecrets.token_hex(16))


def _signin_email_key(email: str) -> str:
    return f"signin:email:{email}"


def _signin_keys(request: Request, email: str) -> tuple:
    """``((ip_key, limit, window), (email_key, limit, window))``；email 为空则只有 IP 桶。"""
    buckets = [(f"signin:ip:{_client_ip(request)}", configs.signin_ip_rate_limit, _SIGNIN_IP_WINDOW)]
    if email:
        buckets.append((
            _signin_email_key(email),
            configs.signin_email_rate_limit,
            configs.signin_email_rate_window,
        ))
    return tuple(buckets)


def _signin_over_limit(request: Request, email: str) -> bool:
    """任一桶超限。只读，不计数 —— 计数发生在密码错误时。"""
    return any(
        ratelimit.over_limit(key, limit, window)
        for key, limit, window in _signin_keys(request, email)
    )


def _signin_record_failure(request: Request, email: str) -> None:
    """密码错误才记账。登录成功不计数：正常用户换设备连登几次不该把自己锁在门外。"""
    for key, limit, window in _signin_keys(request, email):
        if limit > 0:
            ratelimit.hit(key, window)


# --------------------------------------------------------------------------- routes

@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    from gateway.referrals import registration_offer
    code = str(request.query_params.get("code", ""))[:80]
    ref = str(request.query_params.get("ref", ""))[:80]
    return _render_with_csrf(request, "register.html", {"error": None, "code": code, "ref": ref, "offer": registration_offer(ref, code), **_turnstile_ctx()})


@app.post("/register")
async def register(request: Request):
    form = await request.form()
    email = (form.get("email") or "").strip().lower()
    password = form.get("password") or ""
    confirm = form.get("confirm") or ""
    csrf = form.get("csrf_token") or ""
    _verify_csrf(request, csrf)
    from gateway.referrals import registration_offer
    ctx = {**_turnstile_ctx(), "code": str(form.get("code") or "").strip()[:80], "ref": str(form.get("ref") or "").strip()[:80]}
    ctx["offer"] = registration_offer(ctx["ref"], ctx["code"])

    def fail(msg: str, code: int = 400):
        return _render_with_csrf(
            request, "register.html", {**ctx, "error": msg, "email": email}, status_code=code
        )

    # 1) 同 IP 注册限流（防脚本批量注册）
    if not ratelimit.allow(f"register:{_client_ip(request)}", configs.register_rate_limit):
        return fail("注册过于频繁，请稍后再试", 429)

    # 2) 人机验证（未配置 Turnstile 时自动跳过）
    ok, ts_err = await _turnstile_check(request, form.get("cf-turnstile-response") or "")
    if not ok:
        return fail(ts_err)

    # 3) 字段校验
    #
    # 前端 register.html 有一段 ``checkPw`` 在比 confirm，但那只挡得住用它的人：
    # 删掉 onsubmit / 把字段改成 text 就能绕开。此前服务端**完全不读** confirm，于是
    # 「两次密码不一致」会建号成功并跳 Dashboard，而生效的是第一个框里的密码 ——
    # 用户以为设了第二个，下次登录 100% 失败且得不到任何解释。一致性必须服务端说了算。
    if not _valid_email(email):
        return fail("请输入有效邮箱")
    if len(password) < 8:
        return fail("密码至少 8 位")
    if len(password) > _MAX_PASSWORD_LEN:
        return fail(f"密码不能超过 {_MAX_PASSWORD_LEN} 位")
    if confirm != password:
        return fail("两次输入的密码不一致")
    if store.get_user_auth(email):
        return fail("该邮箱已注册")

    seed = pysecrets.token_hex(16)
    need_verify = configs.require_email_verification
    # 注册与试用赠额同一事务：若赠额写入失败，user_auth 行一起回滚，不留无额度僵尸账号。
    try:
        store.create_user_with_trial(
            email,
            password_hash=hash_password(password),
            seed=seed,
            status="unverified" if need_verify else "active",
            trial_tier=trials.TRIAL_TIER,
            trial_total=trials.SIGNUP_TRIAL_COUNT,
            trial_seconds=3600,
            referral_code=ctx["ref"],
        )
    except store.StoreError:
        logger.error("[user] 注册写库失败")
        return fail("注册暂时不可用，请稍后重试", 503)
    # users 已与账号和试用额度一起提交；只发布这个 Seed，避免重写其他绑定/历史。
    globals.seed_map[seed] = {
        "token": "", "plan_type": trials.TRIAL_TIER, "status": "trial", "conversations": []
    }

    if ctx["code"]:
        from utils import promotions
        promotions.save_pending_code(email, ctx["code"])

    # 4) 需验证邮箱：发验证信并停在提示页（不发登录 session）
    if need_verify:
        token = pysecrets.token_urlsafe(32)
        store.create_email_token(token, email, "verify", int(time.time()) + configs.email_token_ttl)
        sent = await mailer.send_verify_email(email, token, request)
        dev_link = _dev_link(f"/verify-email?token={token}")
        return _render_with_csrf(
            request, "verify_email.html",
            {**ctx, "mode": "sent", "email": email, "sent": sent, "dev_link": dev_link},
        )

    from utils import referrals
    referrals.verified(email)
    if ctx["code"]:
        from utils import promotions
        try:
            promotions.consume_pending_code(email)
        except promotions.PromotionError:
            # Invalid/paused codes must not undo a successful registration.
            return _login_redirect(request, email, "/benefits?" + urlencode({"code": ctx["code"]}))
        return _login_redirect(request, email, "/benefits")
    return _login_redirect(request, email, "/benefits" if ctx["ref"] else "/dashboard")


@app.get("/signin", response_class=HTMLResponse)
async def signin_page(request: Request, reason: str = ""):
    """登录页。``reason`` 来自被吊销 / 被下线的会话（见 ``_BLOCKED_QUERIES``）。

    区分「被踢下线」和「本来就没登录」：前者要给一句解释，否则用户在另一台设备上
    只看到莫名跳回登录页，会当成 bug 报上来，而不是「安全措施生效了」。

    四种原因必须说成四种话：封禁说成「密码变了」会让被封的人去走一遍找回密码，
    然后在成功改密后继续被挡，白跑一趟还以为是系统故障；注销说成「被停用」会让用户
    去找客服，而其实正确的动作是「用邮件里的链接撤销」。
    """
    if reason == "pw_changed":
        notice = "密码已变更，此设备的登录状态已失效，请用新密码重新登录"
    elif reason == "signed_out":
        notice = "此设备已被下线。如非本人操作，请立即修改密码。"
    elif reason == "disabled":
        notice = "该账号已被停用，如有疑问请联系客服"
    elif reason == "deletion":
        notice = "该账号已申请注销，如非本人操作，请用注销确认邮件中的链接撤销"
    else:
        notice = None
    return _render_with_csrf(request, "signin.html", {
        "error": None, "notice": notice,
        "next": _safe_return_target(request.query_params.get("next", "")),
    })


@app.post("/signin")
async def signin(request: Request):
    form = await request.form()
    destination = _safe_return_target(form.get("next") or "")
    email = (form.get("email") or "").strip().lower()
    password = form.get("password") or ""
    csrf = form.get("csrf_token") or ""
    _verify_csrf(request, csrf)

    def fail(msg: str, code: int):
        return _render_with_csrf(
            request, "signin.html", {"error": msg, "email": email, "next": destination}, status_code=code
        )

    # 两个桶都在验密码之前查（验密码要跑 10 万轮 PBKDF2，不先卡住的话这个口
    # 本身就是放大 CPU 消耗的入口）：
    #  - IP 桶挡「一个来源狂试很多账号」；
    #  - 账号桶挡「一个账号被很多 IP（代理池 / 肉鸡）轮流试」，撞库换 IP 绕不过。
    #
    # 账号桶**连正确密码一起挡**。反过来做（「密码对就放行」）等于取消账号桶：
    # 攻击者可以无限次提交，撞对的那一次照样放行，桶只是把错误码从 401 换成 429 ——
    # 而撞库防护的全部价值就在于让他到不了那一次。代价是「知道邮箱的人能把你锁在门外」，
    # 用两个出口化解：
    #  - 登录成功立刻清桶（本人笔误不会累积到下一次）；
    #  - 「忘记密码」走邮箱令牌、不受本桶约束，重置成功即清桶 ——
    #    被锁的人永远有一条攻击者关不掉的回家路（他控制不了受害者的邮箱）。
    if _signin_over_limit(request, email):
        return fail(_THROTTLE_MSG, 429)

    row = store.get_user_auth(email)
    # 查无此人也跑一次哈希：否则「立刻返回」与「算 10 万轮」的耗时差本身就是账号枚举接口
    if row:
        ok = verify_password(password, row.get("password_hash") or "")
    else:
        verify_password(password, _DUMMY_HASH)
        ok = False
    if not ok:
        _signin_record_failure(request, email)
        return fail("邮箱或密码错误", 401)

    # 成功即清账号桶：否则本人 4 次笔误 + 攻击者补 1 次就被锁，太脆
    ratelimit.reset(_signin_email_key(email))

    # 封禁 / 注销中的账号：口令正确也不发会话。放在验密之后 —— 否则这个分支就成了
    # 「输入任意密码即可查询该邮箱是否被封」的状态预言机。
    status = _status_of(row)
    if status == _PENDING_DELETION_STATUS:
        # 说清「什么时候删」和「怎么撤销」：这是用户唯一能自救的一条路。
        due = row.get("deletion_due_at")
        when = f"，数据将于 {account_security.date_text(due)[:10]} 删除" if due else ""
        return fail(f"该账号已申请注销{when}。如非本人操作，请用注销确认邮件中的链接撤销。", 403)
    if status in _REVOKED_STATUSES:
        return fail("该账号已被停用，如有疑问请联系客服", 403)

    # 需邮箱验证但尚未验证 → 拦截（防止未验证账号直接使用）
    if configs.require_email_verification and (row.get("status") or "") != "active":
        return fail("邮箱尚未验证，请先查收验证邮件", 403)
    return _login_redirect(request, email, destination)


@app.post("/signout")
async def signout(request: Request):
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    # 退出登录 = 下线**这一台**：会话行如实标成已下线，会话列表里不会留下一条「活跃」
    # 的幽灵。其它设备不受影响（这正是它与改密、封禁的区别）。
    # 不查库确认登录态：退出本身不该因为会话已过期而失败，拿不到 sid 就当无事发生。
    email = (_session_payload(request.cookies.get(configs.user_session_cookie) or "")
             or {}).get("email") or ""
    sid = _session_id_of(request)
    if sid and email:
        store.revoke_user_session(sid, email=email, reason="signout")
    resp = RedirectResponse(url="/", status_code=303)
    # 聊天镜像下发的那条 Seed cookie 也是凭据（它本身就等于「以该付费账号进入」的
    # 钥匙，有效期到 2099，且不是 HttpOnly —— 我们 origin 上任何 JS 都读得到，包括
    # 转发的上游前端代码）。此前全仓没有任何路径删它：5 处 delete_cookie 无一涉及，
    # 改密码也不清。于是共用电脑上点过「退出登录」之后，那把钥匙仍留在浏览器里。
    #
    # 清 cookie 不影响分享：分享走的是 URL，不是 cookie。要不要连 Seed 本身一起
    # 作废（会让已分享出去的链接立刻失效）是另一个产品决定，这里不做。
    _clear_session_cookies(resp)
    return resp


# ------------------------------------------------------------ 邮箱验证 / 找回密码

# 同一邮箱的重置信冷却。不做成配置项：它跟运营口径无关，3 封/小时对真人足够
# （收不到信的人会先去翻垃圾箱而不是连点 10 次），对邮件轰炸则已经拦掉了量。
_FORGOT_EMAIL_LIMIT = 3


def _forgot_email_window() -> int:
    """账号级冷却的窗口，**跟着 token TTL 走**，不写死 1 小时。

    这两者一旦脱钩就会开出一个「静默空窗」：攻击者 t=0 灌满 3 格，token 在 TTL
    （默认 30 分钟）后全部过期，但槽位还占着 —— 此后到窗口滑走之前，受害者自己点
    「忘记密码」会拿到「已发送」的页面，收件箱里却没有任何可用链接，而这条路正是
    他被登录限流挡住时唯一的出口。让窗口不长于 TTL，槽位释放不会晚于最后一封信失效。

    下限 5 分钟：TTL 配得极短时也别退化成「几乎不限流」，那就成了邮件轰炸口。
    """
    return max(300, min(3600, configs.email_token_ttl))


def _token_state(token: str, kind: str) -> str:
    """返回 token 状态：ok / invalid / expired / used。"""
    row = store.get_email_token(token) if token else None
    if not row or row.get("kind") != kind:
        return "invalid"
    if row.get("used"):
        return "used"
    if int(row.get("expires_at") or 0) < int(time.time()):
        return "expired"
    return "ok"


def account_is_disabled(email: str) -> bool:
    """账号是否处于「靠证明邮箱所有权也恢复不了」的状态。

    封禁必须是一条**单向**的状态：任何「证明你是本人」的流程（验证邮箱、重置密码）
    都只该恢复登录能力，而不该顺手把人解封。否则封禁形同虚设 —— 被封的人控制着
    自己的邮箱，走一遍找回密码就把自己放回来了。

    账号注销同理，而且是这里新增的一条：注销申请只能由注销确认邮件里那枚 token 撤销，
    不能被「忘记密码」抹掉 —— 否则任何拿到邮箱的人都能替用户取消一个他明确做出的删除
    决定。两者的共同点是「邮箱所有权不足以改变状态」，所以合成一个判据。

    查不到行按「未停用」处理：调用方各自有「账号不存在」的处理，语义不在这里混淆。
    """
    row = store.get_user_auth(email) or {}
    return _status_of(row) in _LOGIN_BLOCKED_STATUSES


@app.get("/verify-email", response_class=HTMLResponse)
async def verify_email_page(request: Request, token: str = ""):
    """邮箱验证链接落地页：校验 token → 置 status=active（被封禁账号除外）。"""
    state = _token_state(token, "verify")
    email = ""
    promotion_message = ""
    if state == "ok":
        row = store.get_email_token(token)
        email = row.get("email") or ""
        store.mark_email_token_used(token)
        if account_is_disabled(email):
            # 验证邮箱只该把 unverified 变 active，不该覆盖 banned。
            logger.warning("[user] verify-email ignored for a disabled account")
        else:
            store.upsert_user_auth(email, status="active")
            from utils import promotions, referrals
            try:
                referrals.verified(email)
            except store.StoreError:
                logger.error("[user] referral award deferred after verification")
                promotion_message = "邮箱已验证，邀请奖励将在进入福利中心时重新核对。"
            try:
                if promotions.consume_pending_code(email):
                    promotion_message = "活动礼包已兑换，请登录福利中心主动开启，成功分配后才计时。"
            except promotions.PromotionError as exc:
                promotion_message = "邮箱已验证，活动码暂未兑换：" + str(exc) + "。可登录福利中心重新填写。"
    return _render_with_csrf(request, "verify_email.html", {"state": state, "email": email, "dev_link": "", "promotion_message": promotion_message})


@app.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(request: Request):
    return _render_with_csrf(request, "forgot_password.html", {"error": None, "sent": False, "dev_link": ""})


@app.post("/forgot-password")
async def forgot_password(request: Request):
    form = await request.form()
    email = (form.get("email") or "").strip().lower()
    _verify_csrf(request, form.get("csrf_token") or "")
    if not ratelimit.allow(f"forgot:{_client_ip(request)}", configs.register_rate_limit):
        return _render_with_csrf(
            request, "forgot_password.html",
            {"error": "请求过于频繁，请稍后再试", "sent": False, "dev_link": ""}, status_code=429,
        )
    # 账号级冷却：只有 IP 桶的话，攻击者换一批 IP 就能对着受害者的邮箱狂发重置信。
    # 静默丢弃而不是回 429 —— 回 429 等于确认「这个邮箱存在且刚被请求过」，
    # 把下面那条「不暴露邮箱是否存在」的口径拆穿了。
    if email and not ratelimit.allow(f"forgot:email:{email}", _FORGOT_EMAIL_LIMIT,
                                     _forgot_email_window()):
        return _render_with_csrf(
            request, "forgot_password.html", {"error": None, "sent": True, "dev_link": ""})
    dev_link = ""
    # 不暴露邮箱是否存在：无论有无账号都提示「已发送」
    if store.get_user_auth(email):
        token = pysecrets.token_urlsafe(32)
        store.create_email_token(token, email, "reset", int(time.time()) + configs.email_token_ttl)
        sent = await mailer.send_reset_email(email, token, request)
        dev_link = _dev_link(f"/reset-password?token={token}")
    return _render_with_csrf(request, "forgot_password.html", {"error": None, "sent": True, "dev_link": dev_link})


@app.get("/reset-password", response_class=HTMLResponse)
async def reset_password_page(request: Request, token: str = ""):
    state = _token_state(token, "reset")
    if state != "ok":
        return _render_with_csrf(
            request, "reset_password.html",
            {"error": "链接无效或已过期，请重新申请", "token": "", "done": False},
        )
    return _render_with_csrf(request, "reset_password.html", {"error": None, "token": token, "done": False})


@app.post("/reset-password")
async def reset_password(request: Request):
    form = await request.form()
    token = form.get("token") or ""
    password = form.get("password") or ""
    _verify_csrf(request, form.get("csrf_token") or "")
    state = _token_state(token, "reset")
    if state != "ok":
        return _render_with_csrf(
            request, "reset_password.html",
            {"error": "链接无效或已过期，请重新申请", "token": "", "done": False}, status_code=400,
        )
    if len(password) < 8:
        return _render_with_csrf(
            request, "reset_password.html",
            {"error": "密码至少 8 位", "token": token, "done": False}, status_code=400,
        )
    if len(password) > _MAX_PASSWORD_LEN:
        # 与注册同一条上限：这里同样是「用户提交的串直接进 PBKDF2」的入口。
        return _render_with_csrf(
            request, "reset_password.html",
            {"error": f"密码不能超过 {_MAX_PASSWORD_LEN} 位", "token": token, "done": False},
            status_code=400,
        )
    row = store.get_email_token(token)
    target = row.get("email")
    # 被封禁 / 注销中的账号不能靠「重置密码」复活。写在最前面：不 bump、不作废 token、
    # 不写新密码 —— 被封的人控制着自己的邮箱，这条路径若能把人放回来，封禁就是装饰。
    if account_is_disabled(target):
        logger.warning("[user] reset-password refused for a disabled account")
        pending = _status_of(store.get_user_auth(target) or {}) == _PENDING_DELETION_STATUS
        message = ("该账号已申请注销，重置密码不能撤销注销；如非本人操作，"
                   "请用注销确认邮件中的链接撤销。" if pending
                   else "该账号已被停用，如有疑问请联系客服")
        return _render_with_csrf(
            request, "reset_password.html",
            {"error": message, "token": "", "done": False},
            status_code=403,
        )
    # 先吊销会话再作废 token：bump 失败时 token 还活着，用户原地重试即可，
    # 不用重走一遍 forgot 流程 —— 别把罕见的 DB 故障摊给刚证明了邮箱所有权的人。
    try:
        store.bump_pw_version(target)
    except store.StoreError as e:
        logger.error(f"[user] reset-password 吊销旧会话失败 {target}: {e}")
        return _render_with_csrf(
            request, "reset_password.html",
            {"error": "旧登录状态未能全部失效，密码未修改，请重试", "token": token, "done": False},
            status_code=500,
        )
    store.mark_email_token_used(token)
    # 重置密码即证明邮箱控制权 → 一并置为 active（上一段已挡住停用账号）。
    # strict：写不进去就不能报「已完成」。静默失败的话页面说改好了，实际密码没变 ——
    # 用户拿新密码登录 401、旧密码却还能用，比直接报错难排查得多。
    try:
        store.upsert_user_auth(
            target, password_hash=hash_password(password), status="active", strict=True)
    except store.StoreError as e:
        logger.error(f"[user] reset-password 写新密码失败 {target}: {e}")
        return _render_with_csrf(
            request, "reset_password.html",
            {"error": "密码未能保存，请重新申请重置链接", "token": "", "done": False},
            status_code=500,
        )
    # 清掉登录失败计数：这是被别人灌满账号桶的用户唯一的回家路（攻击者控制不了受害者的邮箱），
    # 不清的话重置完了照样登不进去，等于这条逃生口是假的。
    ratelimit.reset(_signin_email_key(target))
    return _render_with_csrf(request, "reset_password.html", {"error": None, "token": "", "done": True})


@app.get("/account", response_class=HTMLResponse)
async def account_page(request: Request):
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    row = store.get_user_auth(email) or {}
    seed = row.get("seed") or ""

    # 档位只有一个真相源：已支付且未过期的订单（``utils.entitlements``），与
    # Dashboard 同一条取数路径。
    #
    # 本页曾经读 ``user_auth.tier_id``，而那一列**从来没有人写过**：注册走
    # ``store.create_user_with_trial``，它的 INSERT 不含该列；支付也不回写（订单才是
    # 真相源，见 utils/tiers 的模块文档）。于是 ``normalize_tier_id(None)`` 把每一个
    # 用户都回落成 free —— 付费用户在 Dashboard 看到「PRO · 拼车 · 月卡」，在同一分钟
    # 里打开本页看到的是「免费」。
    #
    # 额度那一行原来是 ``user_usage_total(seed, "free")`` / free 档的 50 次/日：分子
    # 是近 24 小时的请求数（与买没买无关），分母是**免费档**的日额度，而付费档在
    # ``utils.tiers.enforce_tier`` 里根本不按次数计费（``/store`` 的文案也是「套餐
    # 有效期内不限次数使用」）。两个数都不是这个用户实际买到的东西，所以不再展示，
    # 改成按权益性质给一句话。
    now = int(time.time())
    tier_unknown = False
    try:
        tier_id = entitlements.effective_tier_for_email(email, now)
        # 有未过期的已支付订单 = 当前档位来自购买；否则非空的 tier_id 只可能来自
        # 注册试用（``entitlements`` 的固定优先级）。两者的额度语义不同，必须分开。
        paid = bool(entitlements.active_orders(email, now))
    except store.StoreError:
        # 查不出权益时「免费」和「不限次」都是编出来的。页面照常渲染，档位一行如实
        # 说查不到 —— 与 Dashboard 在 ``trial_state`` 故障时的处理同一口径。
        logger.error("[account] entitlement lookup unavailable")
        tier_unknown = True
        tier_id, paid = "", False

    tier = get_tier(tier_id) or {}
    if tier_unknown:
        tier_label, quota_text = "暂时无法查询", "—"
    elif tier_id:
        tier_label = tier.get("label") or tier_id
        if paid:
            quota_text = "有效期内不限次"
        else:
            state = trials.trial_state(email)
            if state.get('mode') == 'time':
                quota_text = (f"试用剩余约 {(state['remaining_seconds'] + 59) // 60} 分钟"
                              if state['started_at'] is not None else "Plus 一小时试用尚未开始")
            else:
                quota_text = f"试用剩余 {state['remaining']} 次（共 {state['total']} 次）"
    else:
        # 没买过 / 买过但已过期。不写「免费」：正式产品没有 free 档，而且这一行以前
        # 说的「免费」正是在这个状态下误导人的那一句。
        tier_label, quota_text = "无有效套餐", "—"

    # 走 _render_with_csrf 而不是裸 templates.TemplateResponse：这里本来就是标准页面渲染，
    # 曾经走裸调用导致页内「退出登录」表单拿不到 token（见 utils.user_csrf 的 docstring）。
    return _render_with_csrf(
        request,
        "account.html",
        {
            "email": email,
            "seed": seed,
            "tier_id": tier_id,
            "tier_label": tier_label,
            "models": tier.get("models") or [],
            "quota_text": quota_text,
            "status": row.get("status") or "active",
        },
    )


# --------------------------------------------------------------- 会话管理 §3.6

# 注销确认邮件里那枚撤销链接的有效期 = 保留期 + 宽限。留宽限的理由：删除实际发生在
# 「到期 + 下一次有人访问设置页」这个不确定的时刻，若链接在到期那一刻就死掉，
# 用户会撞上「数据还在、但撤销不了」的窗口 —— 一个既不能撤销也没被删除的悬空状态。
_CANCEL_GRACE = 7 * 86400

_SETTINGS = "/settings"


def _settings_redirect(msg: str = "", pw_msg: str = "") -> RedirectResponse:
    """回到设置页。参数进 URL，与既有的 ``pw_msg`` 同一口径（模板负责显示）。"""
    params = {k: v for k, v in (("msg", msg), ("pw_msg", pw_msg)) if v}
    url = f"{_SETTINGS}?{urlencode(params)}" if params else _SETTINGS
    return RedirectResponse(url=url, status_code=303)


def _subscription_days(email: str, now: int) -> int:
    """当前有效订阅覆盖的整段天数，用于推导注销保留期；查不到按 0（= 最短保留期）。"""
    try:
        orders = entitlements.active_orders(email, now)
    except store.StoreError:
        # 查不出来时按最短保留期走：保留期给短了用户还有邮件里的撤销链接，
        # 给长了则是「说好 7 天却留了 15 天」—— 两个方向的偏差里前者更可控。
        logger.error("[user] entitlement lookup unavailable for deletion retention")
        return 0
    return max((account_security.subscription_days(o) for o in orders), default=0)


def settings_context(request: Request, email: str, now: Optional[int] = None) -> dict:
    """``/settings`` 的三块数据：身份、会话、注销（危险区）。

    会话列表按 email 取（授权边界在 store 层），当前设备从 cookie 认 —— 从 cookie 认
    而不是从「最后一次登录」猜，是因为同一账号可能有多个同时在线的设备。
    """
    now = int(time.time()) if now is None else int(now)
    row = store.get_user_auth(email) or {}
    rows = store.list_user_sessions(email, limit=account_security.SESSION_LIST_LIMIT)
    sid = _session_id_of(request)
    return {
        "identity": {
            "email": email,
            "created_text": account_security.date_text(row.get("created_at")),
            "status": account_security.account_status(row.get("status") or "active"),
        },
        "sessions": account_security.session_view(rows, current_sid=sid, now=now),
        "current_sid": sid,
        "retention_days": account_security.retention_days(_subscription_days(email, now)),
        "confirm_word": account_security.CONFIRM_WORD,
    }


@app.post("/settings/sessions/revoke")
async def revoke_session(request: Request):
    """下线一台设备（§3.6「逐个下线」）。

    只作废那一行 —— 不动 ``pw_version``。语义差别是实的：改密要换一把新密码，
    而「把这台踢掉」不该要求用户改密码（那正是他被盗用时的额外负担）。
    """
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    sid = (form.get("sid") or "").strip()
    current = _session_id_of(request)
    # email 是必需参数：别人的 sid 传进来也改不动任何行（授权在 store 层就断了）
    revoked = store.revoke_user_session(sid, email=email, reason="revoked")
    if sid and sid == current:
        # 用户把自己这台下线了：这不是错误，等价于在这台设备上退出登录。
        response = RedirectResponse(url=f"{_SIGNIN}?{SESSION_REVOKED_QUERY}", status_code=303)
        _clear_session_cookies(response)
        return response
    return _settings_redirect(msg="已下线该设备" if revoked else "该会话不存在或已下线")


@app.post("/settings/sessions/revoke-others")
async def revoke_other_sessions(request: Request):
    """下线其它所有设备（§3.6「全部下线」）。

    保留本机是有意的选择：把操作者自己一起踢出去的按钮，用户会以为站点坏了 ——
    而止损动作的可用性比它的彻底性更重要（本机的登录态本来就等于用户此刻的凭据）。
    """
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    try:
        count = store.revoke_other_sessions(email, _session_id_of(request), reason="revoked")
    except store.StoreError:
        raise HTTPException(status_code=503, detail="设备下线未完成，请稍后重试") from None
    return _settings_redirect(msg=f"已下线其它 {count} 台设备" if count else "没有其它在线设备")


# --------------------------------------------------------------- 账号注销 §3.6


async def _send_deletion_email(email: str, token: str, due: int, request: Request) -> bool:
    """注销确认信：告知到期日，并给出撤销链接。

    发信失败**不阻断注销** —— 用户要删自己的账号，不能因为我们的 SMTP 挂了就删不掉。
    代价是那封撤销信没发出去，所以结果页会如实说「邮件未发出，请联系客服撤销」，
    而不是一律显示「已发送」。
    """
    url = f"{mailer.link_base_url(request)}/cancel-deletion?token={token}"
    due_text = account_security.date_text(due)[:10]
    html = (
        "<p>我们收到了你的账号注销申请。</p>"
        f"<p>账号数据将于 <b>{due_text}</b> 删除，删除后无法恢复。</p>"
        "<p>如果这并非你本人的操作，请立刻点击下面的链接撤销（链接在你申请期间一直有效）：</p>"
        f'<p><a href="{url}">{url}</a></p>'
        "<p>不做任何操作的话，到期后我们将按申请删除账号数据。订单与支付记录按财务留存"
        "要求保留，席位按既有生命周期释放。</p>"
    )
    return await mailer.send_email(email, "你的账号注销申请已受理", html)


@app.post("/settings/delete-account")
async def delete_account(request: Request):
    """提交注销申请（§3.6「账号注销」）：立即禁用登录，保留期后删除数据。

    三重门槛，缺一不可：CSRF（跨站表单不能替用户删号）、确认词（手滑点不到）、
    当前密码（拿到一张会话 cookie 的人删不掉账号）。合规要求的那句「不得额外索要
    人脸 / 手持身份证」在这里落地：验证的就是用户注册时给的那一个凭据。
    """
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    confirm = (form.get("confirm") or "").strip()
    password = form.get("password") or ""

    # 确认词先判（不花代价）；然后限流 + 验密。``password`` 字段与改密页一样是密码
    # 预言机（拿到 cookie 的人可以在这里猜原密码，猜中即可删号），所以复用同一个账号桶。
    if confirm != account_security.CONFIRM_WORD:
        return _settings_redirect(
            msg=f"请在确认框中原样输入 {account_security.CONFIRM_WORD} 以确认注销")
    pw_key = _signin_email_key(email)
    if ratelimit.over_limit(pw_key, configs.signin_email_rate_limit,
                            configs.signin_email_rate_window):
        return _settings_redirect(msg="密码尝试过于频繁，请稍后再试")

    row = store.get_user_auth(email) or {}
    if not verify_password(password, row.get("password_hash") or ""):
        ratelimit.hit(pw_key, configs.signin_email_rate_window)
        return _settings_redirect(msg="当前密码不正确")

    now = int(time.time())
    paid_days = _subscription_days(email, now)
    due = account_security.deletion_due_at(now, paid_days)
    token = pysecrets.token_urlsafe(32)
    try:
        store.request_account_deletion(email, due_at=due, now=now,
                                       cancel_token=token, token_expires_at=due + _CANCEL_GRACE)
    except store.StoreError as e:
        logger.error(f"[user] 注销申请写库失败: {e}")
        return _settings_redirect(msg="注销暂时无法提交，请稍后重试")

    # 立即禁用登录。两条独立机制同时生效：状态（pending_deletion 被 _current_email
    # 挡下）与版本号（旧 token 全部对不上）。任一条失效，另一条仍然拦得住。
    try:
        store.bump_pw_version(email)
    except store.StoreError as e:
        logger.error(f"[user] 注销后吊销会话失败: {e}")

    sent = await _send_deletion_email(email, token, due, request)
    if not sent:
        logger.warning("[user] 注销确认信未发出（SMTP 未配置或发送失败）")

    response = _render_with_csrf(
        request,
        "account_deletion.html",
        {
            "mode": "submitted",
            "email": email,
            "due_text": account_security.date_text(due),
            "retention_days": account_security.retention_days(paid_days),
            "sent": sent,
            "dev_link": _dev_link(f"/cancel-deletion?token={token}"),
        },
    )
    _clear_session_cookies(response)
    return response


@app.get("/cancel-deletion", response_class=HTMLResponse)
async def cancel_deletion_page(request: Request, token: str = ""):
    """撤销注销的落地页。**只渲染确认表单，不改变状态。**

    邮箱网关会预取邮件里的链接（Outlook Safe Links 一类），GET 直接生效等于让一个
    抓取器替用户点了「撤销」—— 那会让注销静默失效，而用户以为它已经生效了。
    """
    state = _token_state(token, "cancel_deletion")
    email = ""
    if state == "ok":
        email = (store.get_email_token(token) or {}).get("email") or ""
        if not store.get_user_auth(email):
            state = "gone"
    return _render_with_csrf(
        request, "account_deletion.html",
        {"mode": state, "email": email, "token": token if state == "ok" else "", "sent": True},
    )


@app.post("/cancel-deletion")
async def cancel_deletion(request: Request):
    """执行撤销：状态回到 active，两个时间戳清空。token 一次性。"""
    form = await request.form()
    token = form.get("token") or ""
    _verify_csrf(request, form.get("csrf_token") or "")
    state = _token_state(token, "cancel_deletion")
    if state != "ok":
        return _render_with_csrf(
            request, "account_deletion.html",
            {"mode": state, "email": "", "token": "", "sent": True}, status_code=400,
        )
    email = (store.get_email_token(token) or {}).get("email") or ""
    try:
        restored = store.cancel_account_deletion(email, token=token)
    except store.StoreError:
        raise HTTPException(status_code=503, detail="撤销未完成，请使用原链接稍后重试") from None
    # 恢复不了有两种情形：已经撤销过（幂等），或保留期已到、数据已经删了。
    # 两者都不该报成功 —— 用户必须知道自己的账号现在到底在不在。
    mode = "cancelled" if restored else "gone"
    return _render_with_csrf(
        request, "account_deletion.html",
        {"mode": mode, "email": email, "token": "", "sent": True},
    )
