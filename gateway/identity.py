"""账号身份合成：从 access_token JWT 解码身份字段，合成 NextAuth session。

多账号池会话隔离的关键——每个 SeedToken 映射到池中某个账号，前端应看到该账号的
身份（name/email/account_id/plan_type），而不是账号持有者（owner）的身份。

用途：
  1. 重写 served HTML 的 client-bootstrap session（避免 owner 身份泄漏 + 修复 React #418 水合不一致）
  2. 拦截 /api/auth/session，返回合成 session，移除对 owner session cookie 的依赖
"""
import base64
import hashlib
import json
import time
import copy


# 合成邮箱的保留后缀（RFC 2606 的 .invalid，保证永远不可达）。
MIRROR_EMAIL_DOMAIN = "mirror.invalid"


def is_mirror_email(value) -> bool:
    """该值是否已经是本模块合成的镜像邮箱。

    脱敏必须**幂等**：反代有「缓存命中时重跑一次改写 + 脱敏」的路径，且将来可能
    有别的调用方二次经过。对已经是合成值的字段再取一次摘要会得到另一个地址，
    而 React 水合要求同一账号每次渲染拿到同一个值（见 mirror_email 的 #418 说明）。
    """
    return isinstance(value, str) and value.endswith("@" + MIRROR_EMAIL_DOMAIN)


def mirror_email(user_id: str) -> str:
    """镜像用户的合成邮箱：**稳定、不可反推、与真实身份无关**。

    匿名化不能是「把 email 清空」。官方前端有一条不变量：user 必须**有 email 或
    phone**，两者都为空会让它在渲染时抛错（2026-09-13 浏览器实测：
    「User should have either email or phone number, but none are present」），
    而那个异常会带走依赖用户状态的整块 UI —— 组合框左侧那个「+」工具菜单就在其中，
    深度研究的入口正是它的一项。

    所以做法是**替换**而不是清空：同一账号每次渲染必须得到同一个值，否则 React
    水合会不一致（那正是本模块开头提到的 #418）。摘要取自账号 id，因此它既不泄漏
    持有者身份，也不会在两次渲染之间抖动。``.invalid`` 是 RFC 2606 保留后缀，
    保证它永远不是一个真实可达的域名。
    """
    if not user_id:
        return ""
    return f"{hashlib.sha256(user_id.encode()).hexdigest()[:16]}@{MIRROR_EMAIL_DOMAIN}"


def sanitize_session(session: dict) -> dict:
    """Preserve verified account capabilities, remove private session credentials."""
    result = copy.deepcopy(session)
    # The browser identifies the mirror user with the Seed cookie.  Upstream
    # credentials stay server-side and are injected by the reverse proxy.
    # Keep the field for compatibility with the official session shape, but
    # never expose the account bearer token to a shared user.
    result['accessToken'] = ''
    result['sessionToken'] = ''
    result.pop('refreshToken', None)
    user = result.get('user') or {}
    # email 走合成值而不是空串：见 mirror_email 的说明（空 email + 空 phone 会让
    # 官方前端抛错并带走工具菜单）。phone 保持清空 —— 既然 email 已经满足那条
    # 不变量，就没有必要再编一个电话号码出来。
    for field, value in {'name': 'ChatGPT', 'picture': '',
                         'first_name': 'ChatGPT', 'last_name': ''}.items():
        if field in user:
            user[field] = value
    if 'email' in user:
        user['email'] = mirror_email(user.get('id') or '')
    account = result.get('account') or {}
    for field in ('name', 'account_name'):
        if field in account:
            account[field] = 'ChatGPT'
    for field in ('email', 'account_email'):
        if field in account:
            account[field] = mirror_email(user.get('id') or '')
    return result


def decode_jwt_payload(token: str) -> dict:
    """解码 JWT payload（不校验签名，仅取身份字段）。任何失败返回空 dict。"""
    if not token or "." not in token:
        return {}
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        return json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")))
    except Exception:
        return {}


def decode_account_identity(access_token: str) -> dict:
    """解码账号的等级身份（plan_type / real_email / nickname），供号池归池用。

    AccessToken 在启动时立即解码；Refresh/Session token 在首次换出 access_token 后
    懒解码写回。返回空 dict 表示解码失败（token 非 JWT 或 payload 不可解析）。
    """
    claims = decode_jwt_payload(access_token)
    if not claims:
        return {}
    auth = claims.get("https://api.openai.com/auth", {})
    profile = claims.get("https://api.openai.com/profile", {})
    return {
        "plan_type": auth.get("chatgpt_plan_type") or "unknown",
        "real_email": profile.get("email") or "",
        "nickname": profile.get("name") or "",
    }


def _iso_expiry(exp: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(exp))


def build_session(access_token: str, anonymize: bool = True) -> dict:
    """从账号 access_token 合成 NextAuth session 对象。token 为空/无法解码时返回 {}。

    anonymize=True 时用通用身份（name="ChatGPT"、email 置空）替换真实身份，只保留
    planType / account.id，避免账号持有者身份泄漏给镜像用户。
    """
    if not access_token:
        return {}
    claims = decode_jwt_payload(access_token)
    if not claims:
        return {}

    auth = claims.get("https://api.openai.com/auth", {})
    profile = claims.get("https://api.openai.com/profile", {})
    mfa = claims.get("https://api.openai.com/mfa", {})

    user_id = auth.get("chatgpt_user_id") or auth.get("user_id") or ""
    account_id = auth.get("chatgpt_account_id") or ""
    plan_type = auth.get("chatgpt_plan_type") or "free"
    residency = auth.get("chatgpt_compute_residency") or "no_constraint"
    if anonymize:
        name = "ChatGPT"
        # 合成邮箱而不是空串：官方前端要求 user 至少有 email 或 phone，
        # 两者都空会让它抛错并带走工具菜单（深度研究入口在里面）。见 mirror_email。
        email = mirror_email(user_id)
    else:
        name = profile.get("name") or ""
        email = profile.get("email") or ""
    amr = auth.get("amr") or []

    idp = "auth0"
    sub = claims.get("sub", "")
    if "|" in sub:
        idp = sub.split("|", 1)[0]

    iat = int(claims.get("iat") or 0)
    exp = int(claims.get("exp") or 0)
    mfa_enabled = mfa.get("required") == "yes"

    return {
        "user": {
            "id": user_id,
            "name": name,
            "email": email,
            "idp": idp,
            "iat": iat,
            "amr": amr,
            "acr": ("http://schemas.openid.net/pape/policies/2007/06/multi-factor"
                    if mfa_enabled else "urn:openai:names:acr:default"),
            "mfa": mfa_enabled,
        },
        "expires": _iso_expiry(exp) if exp else "",
        "account": {
            "id": account_id,
            "createdTime": 0,
            "planType": plan_type,
            "structure": "personal",
            "isUsageBasedSeatEnabled": False,
            "isConversationClassifierEnabledForWorkspace": True,
            "hasFloraFeature": False,
            "isFedrampCompliantWorkspace": False,
            "isDelinquent": False,
            "residencyRegion": residency,
            "computeResidency": residency,
        },
        "accessToken": "",
        "authProvider": "openai",
        "sessionToken": "",
    }


def local_chat_session(source: dict) -> dict:
    """Small compatibility projection with no upstream identity or credential."""
    from gateway.chat_access import current
    context = current()
    if context is None:
        return sanitize_session(source)
    uid = 'user-' + hashlib.sha256(context.user_id.encode()).hexdigest()[:24]
    eid = 'workspace-' + hashlib.sha256(context.entitlement_id.encode()).hexdigest()[:24]
    return {
        'user': {'id': uid, 'name': 'ChatGPT', 'email': mirror_email(uid),
                 'idp': 'chatshare', 'amr': [], 'mfa': False},
        'account': {'id': eid, 'planType': context.tier, 'structure': 'personal',
                    'isDelinquent': False},
        'accessToken': '', 'sessionToken': '', 'authProvider': 'chatshare',
        'expires': source.get('expires', ''),
    }


def project_chat_accounts(payload: dict) -> dict:
    """Expose only the selected workspace under the browser's local identity.

    Account capabilities and features remain the upstream values. Mapping keys
    and the documented identity fields change; arbitrary nested IDs do not.
    """
    from gateway.chat_access import current
    context = current()
    accounts = payload.get('accounts')
    if context is None or not isinstance(accounts, dict):
        return payload
    session = local_chat_session({})
    aid, uid = session['account']['id'], session['user']['id']
    selected = accounts.get(aid)
    if selected is None:
        from utils import store, credential_maintenance
        row = store.get_account_snapshot(account_id=context.account_id)
        bundle = credential_maintenance.bundle_for(row) if row else {}
        claims = decode_jwt_payload(bundle.get('access_token') or (row['token'] if row else ''))
        upstream_id = claims.get('https://api.openai.com/auth', {}).get('chatgpt_account_id')
        selected = accounts.get(upstream_id)
        if selected is None and upstream_id:
            selected = next((item for item in accounts.values() if isinstance(item, dict)
                             and isinstance(item.get('account'), dict)
                             and item['account'].get('account_id') == upstream_id), None)
        if row is None and len(accounts) == 1:
            selected = next(iter(accounts.values()))
    if not isinstance(selected, dict) or not isinstance(selected.get('account'), dict):
        payload['accounts'], payload['account_ordering'] = {}, []
        return payload
    selected = copy.deepcopy(selected)
    account = selected['account']
    from gateway.backend import sanitize_account_object
    sanitize_account_object(account)
    account['account_id'] = aid
    account['account_user_id'] = uid + '__' + aid
    for field in ('id', 'workspace_id'):
        if field in account:
            account[field] = aid
    for field in ('user_id', 'account_owner_id'):
        if field in account:
            account[field] = uid
    if 'enable_account_switching' in account:
        account['enable_account_switching'] = False
    if 'disable_account_switching' in account:
        account['disable_account_switching'] = True
    payload['accounts'] = {aid: selected}
    payload['account_ordering'] = [aid]
    for field in ('account_id', 'default_account_id', 'selected_account_id'):
        if field in payload:
            payload[field] = aid
    return payload
