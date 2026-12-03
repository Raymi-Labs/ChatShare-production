"""上游适配器：探活与完整检查（方案 4.4、PRD 08 判定表）。

池子（``pool/health.py``）说「查什么」，这里说「怎么查」。四条设计约束写在这里：

1. **凭据从哪来。** 从 ``Lease`` 里取（``lease.credentials``）：闸口放行时已经把
   凭据、出口、指纹一起读好了。再自己读一遍库会让「凭据从哪来」有两个答案，
   轮换或加密方式一变就得两处同时改。读库那一步（含剥掉 ``sess-`` 存储前缀）
   收在 :mod:`chatshare.upstream.credentials`。

2. **判据不放松**（旧 ``utils/fleet_health.py`` 的模块 docstring 判据约束 1–4）：
   HTTP 200 不构成成功——登录墙、Cloudflare 页面、空 body、非 JSON 一律不算数；
   成功要求 JSON 且身份与凭据自述的一致；请求必须带工作区作用域头，否则 Plus/Pro
   的权益不归属，探到的不是这个账号真实的能力。

3. **读不到就留 None，但绝不能交一份全 None 的答卷。** ``pool.health.judge`` 对全
   None 的 ``Facts`` 会落到「完整检查通过」——那是把「什么都不知道」当成「一切正常」，
   放一个没验过的号上岗。所以只要拿不到用来否证的证据，本模块返回的是**繁忙**那一档
   （``credential_ok=False``），不是一份安静的 None。None 只用于「这一维没读到、但别的
   维度已经给出了结论」的场合。

4. **网络层失败要如实记账，不要装作查过了。** ``probe`` 一律返回
   ``Outcome("network_error")`` 而不是抛（抛出去会让整轮后台检查停在这一步）。
   ``full_check`` 把网络层失败映射成「凭据续期暂时失败」→ 繁忙（PRD 判定表那一行
   本来就写着「续期暂时失败（网络、5xx、429）」）。

**没能在旧代码里找到依据的部分**（详见 work/protocol-notes.md 第 2 节）：订阅到期日与
是否自动续订、账号停用的机器可读字段、清理接口的写方法。那些按官方前端产物里的调用
形状写，逐条标注了不确定性。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import random
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import pybase64

from chatshare import clock, config
from chatshare.db import Db
from chatshare.upstream import client
from chatshare.upstream.gate import Lease, Outcome

# ---------------------------------------------------------------- 上游接口
#
# 路径全部来自旧实现与官方前端产物（``.vscode/extensions/openai.chatgpt-*/webview``
# 里的 f/conversation 调用方），不是猜的。每一条都标了出处。

# 官网会话换票。旧 ``utils/fleet_health.py:_probe_session_exchange`` 用的是同一个端点，
# 也是 ``chatgpt/refreshToken.py`` 换 access token 用的那个。
SESSION_PATH = "/api/auth/session"
# /backend-api/me：凭据维度。旧 ``_probe_account``。
ME_PATH = "/backend-api/me"
# 真实对话链路用的同一条上游接口，旧 ``_probe_service_path``。一次请求同时回答
# 「这条链路通不通」与「账号停没停用」。
INIT_PATH = "/backend-api/conversation/init"
# 工作区与订阅。旧 ``_qualify_import_once`` 用它读实时档位（会话元数据里的档位可能
# 是旧的：订阅失效后 accounts/check 已经降为 free，而 JWT/会话里还写着 plus）。
CHECK_PATH = "/backend-api/accounts/check/v4-2023-04-27"
# 探活：先要 sentinel 令牌，再发一次最小真实生成。旧 ``gateway/f_conversation_gateway``
# 的 ``_server_sentinel`` 与 ``chatgpt/ChatService.py``。
SENTINEL_PATH = "/backend-api/sentinel/chat-requirements"
GENERATE_PATH = "/backend-api/conversation"

# 工作区作用域头。缺了它 Plus/Pro 的权益按「不属于任何工作区」算，探到的可用性
# 不是这个账号真实的可用性（旧模块 docstring 判据约束第 3 条）。
ACCOUNT_HEADER = "chatgpt-account-id"

# 上游自报「账号已停用」的错误码。只认这一个：``account_unavailable`` 也可能是临时的
# 可用性抖动，把它当封禁会让一个好好的号进故障。
DEACTIVATED_MARKER = "account_deactivated"

# conversation/init 的响应形状键。旧实现实测（2026-09-14 生产 pro 账号）该响应带
# limits_progress / blocked_features / model_limits / default_model_slug 等。
# 命中一个就算形状对：上游加字段不该让探针失效，而换端点会同时丢掉全部键。
_INIT_SHAPE_KEYS = ("limits_progress", "blocked_features", "model_limits", "default_model_slug")
# 端点不存在 / 请求形状被拒：这是**关于探针**的事实，不是关于账号的（旧实现的
# ``_classify_optional_probe``）。这些状态码按「不知道」记，不按「坏了」记。
_ENDPOINT_UNSUPPORTED = (400, 404, 405, 410, 501)

# 超时。出网超时由调用方给：客户端默认的流式读超时是 10 分钟，那是给用户的长回答用的，
# 探针不需要等那么久。旧实现给 sentinel 10 秒、生成 30 秒。
SENTINEL_TIMEOUT = (15.0, 30.0)
PROBE_TIMEOUT = (15.0, 90.0)
CHECK_TIMEOUT = (15.0, 30.0)

# 身份声明在 JWT 里的位置（旧 ``_identity_of``）。
_AUTH_CLAIM = "https://api.openai.com/auth"

# 档位别名。**保留 prolite 这个名字**，不折算成 pro：档位不一致进故障是判定表的
# 明文规则，折算等于把一条要人工核对的差异藏起来（旧 ``SUPPORTED_PLAN_TYPES``
# 的注释也是这个理由）。
_PLAN_ALIASES = {
    "free": "free", "plus": "plus", "pro": "pro",
    "prolite": "prolite", "pro lite": "prolite", "pro-lite": "prolite", "pro_lite": "prolite",
}

# ---------------------------------------------------------------- 探活的请求体
#
# 旧 ``chatgpt/ChatService.py:prepare_send_conversation`` 的请求体。字段名与取值都照搬，
# 只把「一条最小消息」填进去。**不改字段名**：这个端点不是公开契约，形状对不上就是
# 一次假故障，而假故障在这里的代价是号被升级为故障、用户被换号。
_TIMEZONE = "America/Los_Angeles"      # 旧 CLIENT_TIMEZONE 的默认值
_TIMEZONE_OFFSET_MIN = -480            # 旧 CLIENT_TIMEZONE_OFFSET_MIN 的默认值
_OAI_LANGUAGE = "en-US"                # 旧 OAI_LANGUAGE 的默认值
_ACCEPT_LANGUAGE = "en-US,en;q=0.9"    # 旧 ACCEPT_LANGUAGE 的默认值

# sentinel 的「假难度」：旧 ``get_requirements_token`` 固定用 0fffff 生成 p 值。
_REQUIREMENTS_DIFFICULTY = "0fffff"
_REQUIREMENTS_PREFIX = "gAAAAAC"       # p 的前缀
_ANSWER_PREFIX = "gAAAAAB"             # proof 的前缀

# 工作量证明的搜索预算。旧默认 POW_BUDGET=2_000_000；实测上游给的难度是**阈值**形式
# （2026-09-27 的真实生成：06640a，约等于 16.7M 里的 4.2e5，命中概率约 2.5%，几十次
# 就中），所以这个预算远远够用。旧实现还额外起了多进程池把搜索摊到 8 个核上——
# **没有移植**：实测单线程几十次命中，进程池在异步服务里是一份不必要的复杂度
# （见 protocol-notes 第 3 节）。
POW_BUDGET = 2_000_000


# ---------------------------------------------------------------- 事实
#
# 状态卡是账号健康的唯一来源，判定表只认这一份事实。字段名与
# ``chatshare.pool.health.Facts`` **逐字相同**：``upstream`` 不能引用 ``pool``，
# 只能自己声明一份同形状的；tests/rule/test_checks.py 用 dataclasses.fields 比对两者，
# 防止两份定义漂移（漂移的后果是判定表读到 None 而当成正常）。


@dataclass(frozen=True)
class CheckFacts:
    """一次完整检查里上游如实回来的事实。读不到的项是 None（「不知道」，不是「正常」）。"""

    credential_ok: bool | None            # 令牌有效 / 续期成功
    credential_rejected: bool             # 明确被拒：需要重新登录、刷新令牌作废
    identity_matches: bool | None         # 上游返回的账号与记录一致
    plan_type: str | None                 # 上游报的档位：plus / pro / free
    subscription_ends_at: int | None
    subscription_auto_renew: bool | None
    account_disabled: bool | None         # 上游明确返回停用、封禁
    conversation_ok: bool | None          # 上游接受对话初始化请求


def _unknown_facts(*, credential_ok: bool | None, credential_rejected: bool = False,
                   identity_matches: bool | None = None) -> CheckFacts:
    """一份「除了这一维，其余都没读到」的答卷。"""
    return CheckFacts(credential_ok=credential_ok, credential_rejected=credential_rejected,
                      identity_matches=identity_matches, plan_type=None,
                      subscription_ends_at=None, subscription_auto_renew=None,
                      account_disabled=None, conversation_ok=None)


def _offline_facts() -> CheckFacts:
    """网络层失败 / 拿不到凭据时的答卷。

    ``credential_ok=False`` 在判定表里是「续期暂时失败」→ 繁忙。刻意**不留**一份
    全 None：全 None 会被判成「完整检查通过」。
    """
    return _unknown_facts(credential_ok=False)


# ---------------------------------------------------------------- 身份
#
# 旧 ``utils/fleet_health.py:_decode_jwt_payload`` / ``_identity_of``。


def _decode_jwt_payload(token: str) -> dict:
    """解码 JWT payload（不校验签名，只取身份与有效期）。读不出来就返回空 dict。"""
    if not token or "." not in token:
        return {}
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")))
    except Exception:                       # noqa: BLE001 - 任何形状不对都是「读不出来」
        return {}
    return payload if isinstance(payload, dict) else {}


def _identity_of(access_token: str) -> tuple[str | None, dict]:
    """返回 ``(原因枚举 or None, {"user_id", "account_id"})``。

    None 表示这枚令牌可以拿去探测；否则调用方必须在**不发请求**的情况下给结论。
    """
    if not access_token or not isinstance(access_token, str):
        return "token_malformed", {}
    claims = _decode_jwt_payload(access_token)
    if not claims:
        return "token_malformed", {}
    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        return "token_malformed", {}
    if exp <= clock.now():
        return "token_expired", {}
    auth = claims.get(_AUTH_CLAIM) or {}
    if not isinstance(auth, dict):
        return "identity_unverifiable", {}
    user_id = auth.get("chatgpt_user_id") or auth.get("user_id") or ""
    if not user_id:
        # 没有账号用户标识 → 无法判断响应属于谁 → 这次探测拿不到可用的证据。
        return "identity_unverifiable", {}
    return None, {"user_id": user_id, "account_id": auth.get("chatgpt_account_id") or ""}


def _api_headers(access_token: str, claims: dict) -> dict[str, str]:
    """backend-api 请求头。工作区作用域头是硬要求（见模块 docstring 判据约束 2）。"""
    headers = {"authorization": f"Bearer {access_token}", "accept": "application/json"}
    account_id = claims.get("account_id")
    if account_id:
        headers[ACCOUNT_HEADER] = str(account_id)
    return headers


def _json_object(body: bytes | None) -> dict | None:
    """正文是 JSON 对象就返回它，否则 None。正文只用于判定，不留存、不进日志。"""
    if not body:
        return None
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------- 两个适配器共用的一段
#
# cleaner.py 也要「按租约出网 + 拿一枚 access token + 读 JSON」。这一段**在
# upstream 层内部共用**，不各自复制一份：凭据口径、会话换票与错误分类只要有两份，
# 就会有一份先漂移，而漂移的表现是「清理认为凭据没问题、健康检查认为有问题」这种
# 两处结论互相矛盾的故障。

async def send(lease: Lease, base: str, method: str, path: str, *,
               timeout: tuple[float, float], **kwargs) -> client.Upstream | None:
    """按租约出网。连不上返回 None（网络层失败），其余异常如实抛。

    只吞网络层失败：``client.request`` 因为「没有出口 / 画像缺 impersonate」抛的
    ValueError 是部署问题，必须让人看见，不能折算成一次「这个号不好」。
    """
    try:
        return await client.request(lease, method, base + path, timeout=timeout, **kwargs)
    except client.UpstreamNetworkError:
        return None


async def session_exchange(lease: Lease, base: str) -> dict:
    """官网会话换票：``GET /api/auth/session``，返回解析后的应答。

    有官网会话就先换票（旧 ``_probe_session_exchange``）：access token 在自己的
    ``exp`` 内一直返回 200，而这条会话可能早已被吊销——只打 ``/backend-api/me``
    的探针看不见这个差别（2026-09 的 Pro 号池事故）。

    连不上抛 ``UpstreamNetworkError``（由调用方按自己的口径记账），上游回了非 200
    或非 JSON 时**返回空 dict**，把判断留给调用方。
    """
    response = await send(lease, base, "GET", SESSION_PATH,
                          headers={"accept": "application/json"},
                          timeout=CHECK_TIMEOUT)
    if response is None:
        raise client.UpstreamNetworkError("会话换票连不上")
    if response.status != 200:
        return {}
    return _json_object(response.body) or {}


async def access_token(lease: Lease, base: str,
                       creds: dict[str, str]) -> tuple[str, dict, str]:
    """拿到一枚可用的 access token，返回 ``(令牌, 身份声明, 拒绝原因)``。

    有官网会话就换票，没有就直接用存着的那一枚。三种失败各自有明确的原因字符串，
    调用方按自己的口径记账（探活记 auth_failed，完整检查按判定表定性）。
    """
    if creds.get("sess"):
        body = await session_exchange(lease, base)
        if not body:
            return "", {}, "会话换票没有可用应答"
        token = body.get("accessToken") or body.get("access_token") or ""
        if not isinstance(token, str) or not token:
            return "", {}, "会话换不出访问令牌（未登录）"
        reason, claims = _identity_of(token)
        if reason is not None:
            return "", {}, reason
        return token, claims, ""
    token = creds.get("at") or ""
    if not token:
        return "", {}, "账号没有任何可用凭据"
    reason, claims = _identity_of(token)
    if reason is not None:
        return "", {}, reason
    return token, claims, ""


# ---------------------------------------------------------------- 浏览器那条路


async def browser_chat_requirements(lease: Lease, base: str) -> tuple[dict | None, Outcome]:
    """给浏览器要一个 sentinel 令牌：**这一步只能在服务端做**。

    官方前端在发消息前会 `POST /backend-api/sentinel/chat-requirements` 拿一个令牌，
    再把它放进 `openai-sentinel-chat-requirements-token` 头。而它自己调不了上游这个
    接口——那需要 access token，而我们**刻意不下发**（它是账号的登录凭据，
    发出去等于送出免费续期）。所以名单里这个前缀写的是「服务端算 sentinel」。

    **PoW 留给浏览器自己解**：那个搜索是几十万次 sha3，我们的 worker 是单进程的，
    替每个用户解会把所有人一起卡住（方案 1.6 第一条硬规矩）。探针那边是后台任务，
    解一次没关系，所以那里是服务端解的。

    返回上游的应答原样（里面只有一个一次性挑战令牌，不含任何账号凭据），
    以及这一次出网的结论——调用方必须如实记账。
    """
    access, claims, rejected = await access_token(lease, base, dict(lease.credentials))
    if not access:
        return None, Outcome("auth_failed", detail=rejected or "没有可用凭据")

    requirements = _requirements_token(_pow_config(lease))
    if requirements is None:
        # 固定难度都解不出来：是**本站算力**的问题，不是这个号的证据。
        return None, Outcome("upstream_error", detail="sentinel p 值未在预算内解出")

    response = await send(lease, base, "POST", SENTINEL_PATH,
                          headers={**_api_headers(access, claims),
                                   "content-type": "application/json"},
                          json_body={"p": requirements},
                          timeout=SENTINEL_TIMEOUT)
    if response is None:
        return None, Outcome("network_error", detail="sentinel 请求连不上")
    body = _json_object(response.body)
    if response.status != 200 or body is None or not body.get("token"):
        return None, response.outcome()
    return body, response.outcome()


# ---------------------------------------------------------------- 工作量证明
#
# 旧 ``chatgpt/proofofWork.py``。算法逐字移植：对一个由 config 拼出来的 JSON 串换掉
# 两个动态位（i 与 i>>1），做 base64 之后与 seed 拼接求 sha3-512，取前 len(difficulty)
# 字节与难度阈值比较。**难度是阈值不是前缀掩码**——`06640a` 是「小于等于 0x06640a」，
# 不是「前 6 个十六进制位等于 06640a」；搞反了会把搜索预算算错三个数量级。


def _pow_search(seed: str, difficulty: str, pow_config: list[Any],
                *, start: int = 0, stop: int = POW_BUDGET) -> tuple[str | None, bool]:
    """在 ``[start, stop)`` 里找答案。命中返回 ``(base64, True)``，否则 ``(None, False)``。

    循环外的准备照搬旧实现：把不变的字节段先拼好，热循环里只做两次整数转字符串。
    """
    diff_len = len(difficulty)
    seed_encoded = seed.encode()
    # config[:3] / config[4:9] / config[10:] 三段是静态的；下标 3 与 9 就是 i 与 i>>1
    # 在 JSON 数组里的位置（旧实现逐字如此，改动会得到一串「解出来但上游不认」的答案）。
    part1 = (json.dumps(pow_config[:3], separators=(",", ":"), ensure_ascii=False)[:-1] + ",").encode()
    part2 = ("," + json.dumps(pow_config[4:9], separators=(",", ":"), ensure_ascii=False)[1:-1] + ",").encode()
    part3 = ("," + json.dumps(pow_config[10:], separators=(",", ":"), ensure_ascii=False)[1:]).encode()
    target = bytes.fromhex(difficulty)

    b64encode = pybase64.b64encode
    sha3_512 = hashlib.sha3_512
    for candidate in range(start, stop):
        payload = (part1 + str(candidate).encode() + part2
                   + str(candidate >> 1).encode() + part3)
        encoded = b64encode(payload)
        if sha3_512(seed_encoded + encoded).digest()[:diff_len] <= target:
            return encoded.decode(), True
    return None, False


def _pow_config(lease: Lease) -> list[Any]:
    """生成 PoW 的 config 数组（18 个位置）。

    形状来自旧 ``get_config``，**取值有几处必须替换**：旧实现从 antiban 指纹、官网首页
    的 script 列表与 dpl 构建号、以及一份固定的浏览器探针常量里取。v2 没有前三样，所以：

    * 屏幕分辨率之和与核数改用账号画像里的真实值；
    * 脚本列表与 dpl 留空（旧实现缓存不到时也是空串）；
    * 设备侧的两个键从旧的候选池里随机取——它们只影响 config 的字节，
      不影响协议形状。

    这些替换是**未经真账号验证**的一处，已写进 protocol-notes 第 3/4 节。
    """
    fingerprint = lease.fingerprint or {}
    screen = fingerprint.get("screen") or {}
    viewport = fingerprint.get("viewport") or {}
    user_agent = str(fingerprint.get("user-agent") or "")
    width = screen.get("width") if isinstance(screen.get("width"), int) else 1920
    height = screen.get("height") if isinstance(screen.get("height"), int) else 1080
    cores = fingerprint.get("hardware_concurrency")
    if not isinstance(cores, int) or isinstance(cores, bool):
        cores = 8

    perf_ms = time.perf_counter() * 1000
    local = datetime.fromtimestamp(clock.now(), tz=timezone(timedelta(minutes=_TIMEZONE_OFFSET_MIN)))
    # 旧 ``get_parse_time`` 的格式：`%a %b %d %Y %H:%M:%S GMT+hh00 (City)`。
    offset_label = f"GMT{_TIMEZONE_OFFSET_MIN // 60:+03d}00"
    parse_time = local.strftime("%a %b %d %Y %H:%M:%S") + f" {offset_label} (Los Angeles)"

    return [
        width + height,
        parse_time,
        4294705152,
        0,
        user_agent,
        "",                       # 官网首页缓存到的 script src（v2 没有这条路）
        "",                       # dpl 构建号（同上）
        _OAI_LANGUAGE,
        _ACCEPT_LANGUAGE,
        0,
        _NAVIGATOR_KEYS[random.randrange(len(_NAVIGATOR_KEYS))],
        _DOCUMENT_KEYS[random.randrange(len(_DOCUMENT_KEYS))],
        _WINDOW_KEYS[random.randrange(len(_WINDOW_KEYS))],
        perf_ms,
        str(uuid.uuid4()),
        "",
        cores,
        clock.now() * 1000 - perf_ms,
    ]


# 旧 ``navigator_key`` / ``document_key`` / ``window_key`` 各是一个固定候选池。
# 这里保留其中的无状态项：池子里那些写死数值的键（如 hardwareConcurrency−32）会与
# 账号画像里的真实核数矛盾，旧实现为此专门打过补丁；直接不取它们更省事。
_NAVIGATOR_KEYS = ("vendor−Google Inc.", "cookieEnabled−true", "languages−en-US,en")
_DOCUMENT_KEYS = ("_reactListeningo743lnnpvdg", "location")
_WINDOW_KEYS = ("__BUILD_MANIFEST", "location", "chrome")


def _requirements_token(pow_config: list[Any]) -> str | None:
    """sentinel 的 ``p`` 值：解一个固定难度的证明题，前缀 gAAAAAC（旧实现）。

    解不出来返回 None，由调用方记成一次上游故障——**不抛**：探针抛出会把整轮后台
    检查停在这一步，而这里失败的原因（预算被改小了、循环被改坏了）本来就不是
    关于这个账号的证据。
    """
    seed = format(random.random())
    answer, solved = _pow_search(seed, _REQUIREMENTS_DIFFICULTY, pow_config)
    return _REQUIREMENTS_PREFIX + answer if solved else None


def _proof_token(seed: str, difficulty: str, pow_config: list[Any]) -> str | None:
    """按上游给的 seed 与难度解题，返回 proof token；没解出来返回 None。"""
    answer, solved = _pow_search(seed, difficulty, pow_config)
    return _ANSWER_PREFIX + answer if solved else None


# ---------------------------------------------------------------- 适配器


class UpstreamChecks:
    """``pool.health.UpstreamChecks`` 的实现。

    ``db`` 不传就按 ``config.settings.db_path`` 自己建一个连接外壳（分层要求：本层
    不能引用 ``pool``，所以读凭据这条路走不了 ``pool.accounts``）。生产装配点是
    ``ops/scheduler.start``，那里调的是无参构造。
    """

    def __init__(self, db: Db | None = None) -> None:
        self._db = db

    # ---------- 出网 ----------

    @property
    def base(self) -> str:
        """上游站点。**只取显式配置**，不回落——回落等于替运维决定打哪个上游。"""
        return config.settings.upstream_base.rstrip("/")

    def _database(self) -> Db:
        if self._db is None:
            self._db = Db(config.settings.db_path)
        return self._db

    async def _send(self, lease: Lease, method: str, path: str, *,
                    timeout: tuple[float, float], **kwargs) -> client.Upstream | None:
        return await send(lease, self.base, method, path, timeout=timeout, **kwargs)

    async def _credentials(self, lease: Lease) -> dict[str, str]:
        """出网要用的凭据。**从租约里取。**

        闸口在放行时已经把凭据和出口、指纹一起读好了；再读一遍库不只是浪费，
        还会让「凭据从哪来」有两个答案——将来轮换或加密方式一变，两处就得同时改。
        """
        return dict(lease.credentials)

    async def _access_token(self, lease: Lease, creds: dict[str, str]) -> tuple[str, dict, str]:
        return await access_token(lease, self.base, creds)

    # ---------- 探活 ----------

    async def probe(self, lease: Lease, *, temporary_chat: bool, message: str) -> Outcome:
        """发一次最小真实生成。

        两段：先要 sentinel 令牌，再 POST 一次生成。第一段的失败按客户端那套分类口径
        如实记（``client.classify``），第二段的失败要看响应本身。

        **网络层失败返回 ``Outcome("network_error")``，不抛**：探针抛出去会让整轮后台
        检查停在这一步（Protocol 的硬要求）。
        """
        try:
            return await self._probe(lease, temporary_chat=temporary_chat, message=message)
        except client.UpstreamNetworkError as exc:
            return client.network_outcome(exc)

    async def _probe(self, lease: Lease, *, temporary_chat: bool, message: str) -> Outcome:
        creds = await self._credentials(lease)
        access_token, claims, rejected = await self._access_token(lease, creds)
        if not access_token:
            # 没有可用凭据：不是网络问题，是一次明确的鉴权失败。
            return Outcome("auth_failed", detail=rejected or "没有可用凭据")

        pow_config = _pow_config(lease)
        requirements = _requirements_token(pow_config)
        if requirements is None:
            # 固定难度都解不出来：预算被改小了，或者搜索循环被改坏了。是本站的问题，
            # 如实记 upstream_error（只记事件、不改状态卡），不造一个假答案送去上游。
            return Outcome("upstream_error", detail="sentinel p 值未在预算内解出")
        sentinel = await self._send(lease, "POST", SENTINEL_PATH,
                                    headers={**_api_headers(access_token, claims),
                                             "content-type": "application/json"},
                                    json_body={"p": requirements},
                                    timeout=SENTINEL_TIMEOUT)
        if sentinel is None:
            return Outcome("network_error", detail="sentinel 请求连不上")
        if sentinel.status != 200:
            return sentinel.outcome()

        body = _json_object(sentinel.body)
        if body is None:
            return Outcome("upstream_error", detail="sentinel 应答不是 JSON")
        chat_token = body.get("token")
        if not chat_token:
            return Outcome("upstream_error", detail="sentinel 没有给出 chat token")

        headers = {**_api_headers(access_token, claims),
                   "accept": "text/event-stream",
                   "content-type": "application/json",
                   "openai-sentinel-chat-requirements-token": str(chat_token)}

        proofofwork = body.get("proofofwork") or {}
        if isinstance(proofofwork, dict) and proofofwork.get("required"):
            # 解题不能占住事件循环：一次搜索可能是几十万次 sha3，同步跑会把所有用户
            # 一起卡住（方案 1.6 的第一条硬规矩）。
            proof = await asyncio.to_thread(
                _proof_token, str(proofofwork.get("seed") or ""),
                str(proofofwork.get("difficulty") or ""), pow_config)
            if proof is None:
                # 没解出来是**本站算力**的问题，不是这个号的证据。记 upstream_error
                # （闸口对它的处理是只记事件、不改状态卡），不记 challenge：那会让
                # 一个好好的号在 24 小时内凑够 3 次「人机挑战」而进故障。
                return Outcome("upstream_error", detail="工作量证明未在预算内解出")
            headers["openai-sentinel-proof-token"] = proof
        # turnstile：官方在这条路径上会要求它，但旧实现在没有配置解题服务时**照常继续**
        # （实测 2026-09-27 的一次真实生成：turnstile_required=true，生成完成）。v2 没有
        # 解题服务，所以这里同样不带这个头——不是漏了，是沿用了既有行为。

        response = await self._send(lease, "POST", GENERATE_PATH, headers=headers,
                                    json_body=_probe_body(lease, message,
                                                          temporary_chat=temporary_chat),
                                    stream=True, timeout=PROBE_TIMEOUT)
        if response is None:
            return Outcome("network_error", detail="生成请求连不上")
        if response.status != 200:
            return response.outcome()

        # 流式响应在头部到达时还不知道正文。读到第一段非空正文就能定性质（这既是
        # 「上游开始出话了」的证据，也是上面那几个头部级失败信号之外唯一要看的东西）。
        try:
            produced = await _first_assistant_text(response)
        finally:
            await response.aclose()
        if not produced:
            return Outcome("upstream_error", detail="生成结束但没有正文",
                           status=response.status)
        return Outcome("ok", detail="探活生成成功", status=response.status)

    # ---------- 完整检查 ----------

    async def full_check(self, lease: Lease) -> CheckFacts:
        """凭据、身份、订阅、停用、对话链路的一次性核查。

        逐维取证，能读多少读多少；只有「身份不一致」与「凭据明确被拒」是当场定性的
        终态，其余维度都继续向下读。读不到的维度留 None——但**至少一个维度必须有
        结论**，否则整份答卷会退化成「全部不知道」而被判成正常（见模块 docstring 第 3 条）。
        """
        try:
            return await self._full_check(lease)
        except client.UpstreamNetworkError:
            return _offline_facts()

    async def _full_check(self, lease: Lease) -> CheckFacts:
        creds = await self._credentials(lease)
        # 拒绝原因不进 Facts：判定表对「没有可用凭据」只有一种结论（故障）。探活那条
        # 路会用到它（探活的 Outcome 有 detail），所以共用的那个函数把它返回出来。
        access_token, claims, _ = await self._access_token(lease, creds)
        if not access_token:
            # 续期明确被拒 → 故障（PRD 判定表「凭据」行最后一行）。
            return _unknown_facts(credential_ok=False, credential_rejected=True)

        # --- 身份：这枚令牌自己说的是谁 ---
        # 「记录」= 这次会话换票拿到的身份（or 令牌自述）。v2 的表里没有持久化上游身份，
        # 所以拿不到两侧可比的标识时留 None，不猜（见 protocol-notes 第 2 节）。
        identity_matches: bool | None = None

        # --- 凭据维：/backend-api/me 认不认这枚令牌 ---
        credential_ok: bool | None = None
        credential_rejected = False
        account_disabled: bool | None = None

        me = await self._send(lease, "GET", ME_PATH, headers=_api_headers(access_token, claims),
                              timeout=CHECK_TIMEOUT)
        if me is None:
            raise client.UpstreamNetworkError("凭据探测连不上")
        if me.status == 200:
            body = _json_object(me.body)
            actual = str(body.get("id") or "") if body is not None else ""
            if not actual:
                # 200 但读不出身份：被挡在登录墙/挑战页后面，或者形状变了。
                # **200 不构成成功**（旧模块 docstring 判据约束第 1 条）。
                credential_ok = False
            elif actual != claims.get("user_id"):
                # 拿到的是别人的身份：安全事件，立即定性（判定表「身份」行）。
                return CheckFacts(credential_ok=False, credential_rejected=False,
                                  identity_matches=False, plan_type=None,
                                  subscription_ends_at=None, subscription_auto_renew=None,
                                  account_disabled=None, conversation_ok=None)
            else:
                credential_ok = True
                identity_matches = True
        else:
            outcome = me.outcome()
            if outcome.verdict == "auth_failed":
                credential_rejected = True
                credential_ok = False
                if outcome.detail == DEACTIVATED_MARKER:
                    account_disabled = True
            else:
                # 限流、挑战、5xx：这一次没验成，但也没说不认这枚令牌。
                credential_ok = False

        # --- 订阅与停用：工作区的实时档位 ---
        plan_type: str | None = None
        ends_at: int | None = None
        auto_renew: bool | None = None
        check = await self._send(lease, "GET", CHECK_PATH,
                                 headers=_api_headers(access_token, claims),
                                 timeout=CHECK_TIMEOUT)
        if check is None:
            raise client.UpstreamNetworkError("订阅探测连不上")
        if check.status == 200:
            entry = _account_entry(_json_object(check.body), claims.get("account_id"))
            if entry is None:
                # 2xx 但形状对不上（工作区不在里面）：这一维没有观测。
                pass
            else:
                live = entry.get("account") or {}
                if isinstance(live, dict):
                    # 读到了就如实记，包括「没被停用」。读不到（下面那个 else 分支）
                    # 才留 None——「没读到」和「读到说没停用」是两件事。
                    if isinstance(live.get("is_deactivated"), bool):
                        account_disabled = bool(live["is_deactivated"])
                    plan_type = _normalize_plan(live.get("plan_type"))
                ends_at, auto_renew = _subscription(entry)
        elif check.outcome().verdict == "auth_failed":
            credential_rejected = True
            credential_ok = False

        if account_disabled:
            # 明确停用：故障，不需要再探对话链路（判定表「停用」行）。
            return CheckFacts(credential_ok=credential_ok, credential_rejected=credential_rejected,
                              identity_matches=identity_matches, plan_type=plan_type,
                              subscription_ends_at=ends_at, subscription_auto_renew=auto_renew,
                              account_disabled=True, conversation_ok=None)

        # --- 对话链路 ---
        conversation_ok: bool | None = None
        init = await self._send(lease, "POST", INIT_PATH,
                                headers={**_api_headers(access_token, claims),
                                         "content-type": "application/json"},
                                json_body={"conversation_mode_kind": "primary_assistant"},
                                timeout=CHECK_TIMEOUT)
        if init is None:
            raise client.UpstreamNetworkError("对话链路探测连不上")
        if 200 <= init.status < 300:
            body = _json_object(init.body)
            if body is not None and any(key in body for key in _INIT_SHAPE_KEYS):
                conversation_ok = True
            else:
                # 2xx 但不是这个端点的形状：surface 变了。没有证据，也没有反证。
                conversation_ok = None
        elif init.status in _ENDPOINT_UNSUPPORTED:
            conversation_ok = None
        elif init.outcome().verdict == "auth_failed":
            credential_rejected = True
            credential_ok = False
            conversation_ok = False
        else:
            conversation_ok = False

        return CheckFacts(credential_ok=credential_ok, credential_rejected=credential_rejected,
                          identity_matches=identity_matches, plan_type=plan_type,
                          subscription_ends_at=ends_at, subscription_auto_renew=auto_renew,
                          account_disabled=account_disabled, conversation_ok=conversation_ok)


# ---------------------------------------------------------------- 完整检查的解析小工具


def _account_entry(payload: dict | None, account_id: object) -> dict | None:
    """从 ``accounts/check`` 的应答里取本账号那一条。

    形状（官方前端产物里的读法）：``{"accounts": {<account_id>: {"account": {...},
    "entitlement": {...}, "last_active_subscription": {...}}}}``。取不到就返回 None——
    **不按「第一个账号」兜底**：多工作区账号取错了对象，读到的是另一个工作区的档位。
    """
    if not isinstance(payload, dict) or not isinstance(account_id, str) or not account_id:
        return None
    accounts = payload.get("accounts")
    if not isinstance(accounts, dict):
        return None
    entry = accounts.get(account_id)
    return entry if isinstance(entry, dict) else None


def _subscription(entry: dict) -> tuple[int | None, bool | None]:
    """从一条 workspace 记录里读订阅到期时间与是否自动续订。

    **旧代码里没有对应实现**：它从不读订阅到期日，也不读是否自动续订（判定表里
    「订阅 7 天内到期且不会自动续订」那一行在旧系统里没有数据源）。这里的字段名与
    位置取自官方前端产物（``entitlement.renews_at`` / ``last_active_subscription.
    will_renew``），**没有对真账号验证过**，见 protocol-notes 第 2 节。

    取不到就返回 None。宁可不判这一条，也不要拿一个猜出来的日期把一个好号判成繁忙。
    """
    entitlement = entry.get("entitlement") or {}
    last = entry.get("last_active_subscription") or {}
    when: int | None = None
    if isinstance(entitlement, dict):
        # cancels_at 是「已取消，到这个点失效」，比 renews_at 更接近「到期」。
        for key in ("cancels_at", "renews_at", "expires_at"):
            when = _epoch(entitlement.get(key))
            if when is not None:
                break
    renew = last.get("will_renew") if isinstance(last, dict) else None
    return when, (renew if isinstance(renew, bool) else None)


def _epoch(value: object) -> int | None:
    """ISO 时间串 → UTC 秒。形状不对返回 None（不猜、不补默认值）。"""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _normalize_plan(value: object) -> str | None:
    """上游档位 → 本站词表。认不出来返回 None（**不折算**成最接近的那一档）。"""
    if not isinstance(value, str):
        return None
    return _PLAN_ALIASES.get(value.strip().lower())


# ---------------------------------------------------------------- 探活的请求体


def _probe_body(lease: Lease, message: str, *, temporary_chat: bool) -> dict:
    """一次最小真实生成的请求体（旧 ``ChatService.prepare_send_conversation`` 的形状）。

    ``temporary_chat`` 落在 ``history_and_training_disabled`` 上：临时对话不进账号历史，
    否则每 6 小时一次的探活会在账号里堆出一串「ping」（方案 4.4、R4 第 1 题）。
    """
    fingerprint = lease.fingerprint or {}
    screen = fingerprint.get("screen") or {}
    viewport = fingerprint.get("viewport") or {}
    return {
        "action": "next",
        "client_contextual_info": _client_contextual_info(screen, viewport, fingerprint),
        "conversation_mode": {"kind": "primary_assistant"},
        "conversation_origin": None,
        "force_paragen": False,
        "force_paragen_model_slug": "",
        "force_rate_limit": False,
        "force_use_sse": True,
        "history_and_training_disabled": bool(temporary_chat),
        "messages": [{
            "id": str(uuid.uuid4()),
            "author": {"role": "user"},
            "content": {"content_type": "text", "parts": [message]},
            "metadata": {},
        }],
        "model": "auto",
        "paragen_cot_summary_display_override": "allow",
        "paragen_stream_type_override": None,
        "parent_message_id": str(uuid.uuid4()),
        "reset_rate_limits": False,
        "suggestions": [],
        "supported_encodings": [],
        "system_hints": [],
        "timezone": _TIMEZONE,
        "timezone_offset_min": _TIMEZONE_OFFSET_MIN,
        "variant_purpose": "comparison_implicit",
        "websocket_request_id": str(uuid.uuid4()),
    }


def _client_contextual_info(screen: dict, viewport: dict, fingerprint: dict) -> dict:
    """浏览器上下文。取账号画像里的真实值：这些字段会进上游的风控模型，
    每个号报一套固定的（而不是每次随机）才是「同一台设备」。缺失的字段按像素下限填，
    不随机——随机数值本身就是一种抖动特征。"""
    def number(value: object, fallback: int) -> int:
        return value if isinstance(value, int) and not isinstance(value, bool) else fallback

    ratio = fingerprint.get("pixel_ratio")
    return {
        "is_dark_mode": False,
        "time_since_loaded": 3000,
        "page_height": number(viewport.get("height"), 900),
        "page_width": number(viewport.get("width"), 1440),
        "pixel_ratio": float(ratio) if isinstance(ratio, (int, float)) else 1.0,
        "screen_height": number(screen.get("height"), 1080),
        "screen_width": number(screen.get("width"), 1920),
    }


async def _first_assistant_text(response: client.Upstream) -> bool:
    """流式读生成结果，判断这一轮有没有真的出话。

    只回答一件事：「**这个号**开始出正文了吗」。读到第一段非空正文就返回 True 并放弃
    后面的内容——探活要的是「能不能生成」这一个比特，不是一份完整回答；把整段回答读完
    等于每次探活都烧掉一次完整生成（方案 4.8 第 1 项的额度约束）。

    **只认 assistant 角色的非空正文。** 这条老接口的流开头会先把用户那一轮原样回显
    出来（旧网关为此专门写了一个 ``is_legacy_echo_event`` 把这些事件丢掉），把回显的
    "ping" 当成回答，等于每一次探活都报成功——一个永远绿灯、什么都测不出来的探针。

    非 JSON 的行（``event:``、``[DONE]``、心跳）跳过：只按 SSE 的 ``data:`` 前缀取载荷，
    取不到 JSON 就当这一行没有信息。
    """
    if response.stream is None:
        return False
    async for chunk in response.stream:
        for line in chunk.split(b"\n"):
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                event = json.loads(payload)
            except (ValueError, TypeError):
                continue
            if not isinstance(event, dict):
                continue
            message = event.get("message")
            if isinstance(message, dict) and _assistant_text(message):
                return True
    return False


def _assistant_text(message: dict) -> bool:
    """这条消息是不是「助手说了非空的话」。"""
    author = message.get("author")
    if not isinstance(author, dict) or author.get("role") != "assistant":
        return False
    content = message.get("content")
    if not isinstance(content, dict):
        return False
    parts = content.get("parts")
    if not isinstance(parts, list):
        return False
    return any(isinstance(part, str) and part.strip() for part in parts)
