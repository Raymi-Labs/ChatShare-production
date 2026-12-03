"""身份投影（方案 3.3）。

旧做法是「扫描 JSON，看哪个字段长得像邮箱就替换」——约 700 行启发式，
自己登记了 9 类识别不了的情形。猜，就会有漏。

这里换成两条明确规则：

  1. **凭据字段按名字一律清掉**，不管出现在哪一层、哪个接口。
     这些名字是具体的（`accessToken`、`sessionToken` …），按名字清是安全的，
     而且形状变了也不会漏。
  2. **显示身份按接口名单投影**：哪些字段要显示、显示成什么，逐接口写明。

两种档位：

  拼车（scrub）        —— 身份也遮。一个号上有多个用户，谁都不该看到运营方的账号身份。
  独享（tokens_only）—— 身份照显，只清凭据。用户 2026-09-30：「连这个身份都不用遮挡，
                        只要他不能乱改就行」。但凭据必须清：号会被回收再分配，
                        上一任手里的令牌能让下一任的对话被读到。

**为什么独享也要清凭据**（三条都是会真实发生的）：
  1. 号释放回池再分配，上任的令牌仍可用，能读新用户的对话
  2. 令牌等于绕开全部收费控制——到期了照样能用
  3. 界面上挡住了改密码，但拿着令牌直接调接口是挡不住的
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

Mode = Literal["scrub", "tokens_only"]

# 凭据类字段：任何层级出现都清空。名字具体，不会误伤。
_CREDENTIAL_KEYS = frozenset({
    "accessToken", "access_token",
    "sessionToken", "session_token",
    "refreshToken", "refresh_token",
    "idToken", "id_token",
    "clientToken", "client_token",
    "oai-sc", "oaiSc",
    "deviceToken", "device_token",
})

# 身份类字段：拼车档清成合成值，独享档保留。
_IDENTITY_KEYS = frozenset({
    "email", "name", "picture", "image", "phone_number", "phoneNumber",
    "organizations", "organization", "org_name", "orgName",
    "given_name", "family_name", "preferred_username",
})

# 带身份的编号字段，按名字清就够安全——这些名字不会出现在对话、消息、文件上。
_IDENTITY_ID_KEYS = frozenset({
    "userID", "userId", "user_id",
    "accountId", "account_id", "workspaceId", "workspace_id",
    "organizationId", "organization_id", "org_id",
})

# 裸 `id` 不能按名字清：对话、消息、文件、模型的编号字段都叫 `id`，
# 全换掉会把这些对象互相指认的关系拆散，应用当场坏掉。
# 所以看**父键**——只有装身份的那几种容器里的 `id` 才是上游身份编号。
# 这一条是 V1 泄漏的一半：那份 `/codex` 页面里带的就是上游形状的用户编号
# 和 UUID 形状的账号编号。
_ID_CONTAINER = {
    "user": "id",
    "profile": "id",
    "account": "account_id",
    "workspace": "account_id",
    "organization": "account_id",
}

_BOOTSTRAP_RE = re.compile(
    r'(<script\b[^>]*\bid="client-bootstrap"[^>]*>)(.*?)(</script>)', re.DOTALL)


def _digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def synthetic_identity(owner_id: str, account_id: str) -> dict:
    """给一个人造一套稳定的合成身份。

    按**人**派生而不是按号：页面启动数据里显示的是「你」，同车不同的人应该看到
    各自的合成身份。按号派生的话，同车两个人会看到完全一样的身份，
    那反而不像一个个人的账号。

    同一个人每次得到同样的值——身份在会话之间来回跳会触发官方前端重载。
    """
    d = _digest(owner_id, account_id)
    return {
        "id": f"user-{d[:24]}",
        "account_id": f"workspace-{d[24:48]}",
        "email": f"{d[:16]}@mirror.invalid",
        "name": "ChatGPT",
    }


def scrub_value(node: Any, *, mode: Mode, identity: dict, parent: str = "") -> Any:
    """递归处理一个 JSON 结构。

    `parent` 是所在字典的键，只用来判断裸 `id` 属于哪类容器。
    """
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key in _CREDENTIAL_KEYS:
                out[key] = ""                      # 凭据一律清空，两种档位都是
                continue
            if mode == "scrub":
                if key in _IDENTITY_KEYS:
                    out[key] = _identity_for(key, identity)
                    continue
                if key in _IDENTITY_ID_KEYS:
                    out[key] = _id_for(key, identity)
                    continue
                if key == "id" and parent in _ID_CONTAINER:
                    out[key] = identity[_ID_CONTAINER[parent]]
                    continue
            out[key] = scrub_value(value, mode=mode, identity=identity, parent=key)
        return out
    if isinstance(node, list):
        return [scrub_value(item, mode=mode, identity=identity, parent=parent)
                for item in node]
    if isinstance(node, str) and mode == "scrub":
        return _mask_emails(node, identity)
    return node


# 邮箱按**形状**认，不按键名认。
#
# 为什么不能只靠键名：持有者的邮箱不总是待在一个叫 `email` 的键里。实测抓到两处，
# 键名规则一处都覆盖不到：
#
#   1. `auth.reauthenticationParams.login_hint` —— 一个平平常常的字符串值；
#   2. 一段**被序列化成字符串的 JSON**（`{"email":…,"ip":…}`）—— 它在解析外层
#      JSON 时只是一个字符串，键名规则看不见里面；
#
# 按形状认，这两处一次都盖住，以后再冒出第三处也不用改代码。合成身份本身就是
# `…@mirror.invalid`，替换成它自己是幂等的，反复经过不会累积改动。
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def _mask_emails(text: str, identity: dict) -> str:
    return _EMAIL_RE.sub(identity["email"], text)


def _identity_for(key: str, identity: dict) -> Any:
    if key in ("email", "preferred_username"):
        return identity["email"]
    if key in ("name", "given_name", "family_name"):
        return identity["name"]
    if key in ("picture", "image"):
        return ""
    if key in ("phone_number", "phoneNumber"):
        return ""
    if key in ("organization", "organizations", "org_name", "orgName"):
        return []
    return ""


def _id_for(key: str, identity: dict) -> str:
    return identity["account_id"] if "account" in key or "workspace" in key or "org" in key \
        else identity["id"]


def scrub_json_text(text: str, *, mode: Mode, identity: dict) -> str:
    """给一段 JSON 文本做投影。解析失败就原样返回，由调用方决定怎么处置。

    这里不静默兜底成「清空」——调用方必须知道自己拿到的是什么。
    """
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    return json.dumps(scrub_value(payload, mode=mode, identity=identity),
                      ensure_ascii=False, separators=(",", ":"))


def scrub_bootstrap_html(html: str, *, mode: Mode, identity: dict) -> str:
    """改写页面里那段启动数据。

    官方页面把账号持有者的身份和凭据嵌在 `client-bootstrap` 里（约 510KB 的
    完整启动状态）。不清它，用户就能看到持有者是谁、拿到他的令牌。
    """
    def replace(match: re.Match) -> str:
        head, body, tail = match.group(1), match.group(2), match.group(3)
        projected = scrub_json_text(body, mode=mode, identity=identity)
        return head + projected + tail

    return _BOOTSTRAP_RE.sub(replace, html)


# ---------------------------------------------------------------- 逐接口投影

# 这些接口只保留列出的字段，其余丢掉。方向是「只留我要的」，不是「去掉我不要的」。
_ENDPOINT_KEEP = {
    "backend-api/me": ("id", "email_domain_type", "created", "has_payment_method",
                       "plan_type", "is_adult", "amr", "mfa_enabled"),
    "backend-api/subscriptions": ("plan_type", "is_delinquent", "will_renew",
                                  "billing_period", "expires_at", "has_active_subscription",
                                  "account_id", "subscription_plan", "seats_in_use"),
}

# 「留下的这个字段，值也要换成合成身份」。
#
# **`/backend-api/me` 的顶层 `id` 是漏网的持有者编号。** 裸 `id` 的按容器判断
# （`_ID_CONTAINER`）只认 `user`/`account` 这些父键，而这个 `id` 在顶层，
# 于是持有者的真实编号（`ua-…`）原样下发——**既是泄漏，又会让前端把账号判成过期**：
# 它拿 `/me` 的身份和页面启动数据里的合成身份一比，对不上就重载成匿名态，
# 表现是页面在、发消息毫无反应。实测就是这样。
_ENDPOINT_IDENTITY = {
    "backend-api/me": {"id": "id"},
}


def _endpoint_key(path: str) -> str:
    normalized = "/" + path.strip("/")
    return normalized.replace("/backend-alt/", "/backend-api/", 1).split("?")[0]


def project(payload: Any, path: str, *, mode: Mode, identity: dict) -> Any:
    """按接口投影。

    收窄字段这一步**只在拼车档做**。独享档不遮身份（方案 3.3），把邮箱、
    组织这些字段丢掉就违反了「独享像自己的号」——用户看不到自己租的是哪个号。
    """
    if mode == "scrub":
        key = _endpoint_key(path)
        for prefix, keep in _ENDPOINT_KEEP.items():
            if key == "/" + prefix or key.startswith("/" + prefix + "/"):
                if isinstance(payload, dict):
                    payload = {k: v for k, v in payload.items() if k in keep}
                    for field, identity_key in _ENDPOINT_IDENTITY.get(prefix, {}).items():
                        if field in payload:
                            payload[field] = identity[identity_key]
                break
    return scrub_value(payload, mode=mode, identity=identity)
