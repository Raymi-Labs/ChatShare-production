"""WebSocket 中继（方案 3.6）。

**为什么必须有它。** 有一种回复只通过长连接送达。实测 2026-09-14（旧系统 B8）：
上游交接出去的那一轮回复走的是 ``GET /backend-api/celsius/ws/user`` 响应里宣告的
那个 socket，而官方前端是**直连上游主机**的——本站的全部前提恰恰是用户连不上上游。
一次插桩会话里（document load 之前给 WebSocket 打过补丁、按作曲家的默认档位发一轮）
那个 socket 在约 50 秒里被构造了 5 次，``open`` / ``error`` / ``close`` 一次都没有
触发；手工 ``new WebSocket(...)`` 连同一台主机，整个观察窗口停在 ``readyState`` 0
（CONNECTING）。包是被**丢掉**的，不是被拒——浏览器因此永远不知道连不上，只会重试。
交接项里的 ``subscribe_ws_topic`` 永远走不到，那一轮在屏幕上就是「Something went
wrong」，而且是在**默认**思考档位上。

**所以 socket 在我们这里终止。** 官方前端拿到的是被改写过的地址：指向本站、带一个
服务端签发的不透明引用。浏览器连过来时我们再把引用还原成上游地址去连。

这里定死三件事：

  1. **改写**：上游地址只从上游响应里来，且必须过 :func:`trusted_upstream_socket_url`
     那道闸（为什么每一条检查都在那里）。浏览器能看到的地址里永远不含上游的能力
     （verify token、路径）。
  2. **引用**：不透明，绑定登录态与域，随登录态过期。真地址只存在服务端。
  3. **帧规则**：出站只放通观测到的 Celsius pubsub 命令形状，认不出的一律 1008；
     入站文本帧按身份投影清洗，和 HTTP 响应同一条规则。

**传输层不在这个模块里。** 出网点必须唯一（``tests/rule/test_layering.py`` 守着），
真正的上游连接由 ``chatshare/upstream/`` 提供，接口是下面的 :class:`SocketConnector`。
本模块只认 :class:`Link` 这个形状——上游一端和浏览器一端形状相同，所以两边共用一个
协议，中继逻辑可以完全离线测。

**本模块不注册 HTTP 路由。** 响应改写由 ``mirror/proxy.py`` 在投影那一步调用
（:func:`rewrite_websocket_urls`）。旧系统在这里踩过：一个靠模块导入注册的 HTTP 路由
可能落在贪婪通配路由之后，然后**静默永不匹配**——代码是对的、导入也在，功能是死的。
WebSocket 路由不存在这个问题（按协议类型匹配，HTTP 通配路由挡不住它），
它单独放在 ``chatshare/site/routes_ws.py``。
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Literal, Mapping, Protocol
from urllib.parse import urlsplit

from chatshare import clock, config, ids
from chatshare.db import Db
from chatshare.errors import AccountUnavailable, Denied
from chatshare.mirror.identity import scrub_value
from chatshare.upstream import client
from chatshare.upstream.gate import Lease, Outcome

# 中继路径。**浏览器看到的地址就是本站这个前缀下的**，上游的能力一个字节都不进去。
RELAY_PATH_PREFIX = "/backend-api/celsius/ws-relay"

# 不透明引用在路径里的那一段：{RELAY_PATH_PREFIX}/ref/{引用}
REF_SEGMENT = "ref"

# 一帧的上限。上游的正常帧远小于这个数；超过说明对面在发不是帧的东西。
MAX_FRAME_BYTES = 4 * 1024 * 1024

# 上游地址的长度上限。挡在解析器之前：这么长的输入不值得信任解析器的行为。
MAX_URL_CHARS = 8192

# 会话与席位的复查间隔。旧实现是 1 秒（那是它当时的实测用法），这里放慢到 30 秒：
# 每次复查都是一次主库读，而 30 秒的窗口足够——席位真的变了（换号、到期、故障换号）
# 之后用户页面本来就会重载，重载会带来一个新的引用。
RECHECK_SECONDS = 30.0

# 引用的落库位置：`chatshare/schema.sql` 的 `socket_refs`（**表结构只有那一处**）。
# 本模块是它唯一的写入点和读取点。表里的 `upstream_url` 是凭据类内容
# （它带上游的 verify token，等于一把钥匙），所以要记住两件事：不进日志；
# `ref_digest` / `sid_digest` 存摘要不存原文——库被读走一份，里面的引用
# 也不能直接拿去用。
#
# 这里不再内嵌一份建表 SQL：两个地方各说一遍表结构，迁移时只改一处就分叉了。


# 摘要的域分隔。同一个字符串出现在另一张表里也不会互相对照得上。
_REF_SALT = "socket-ref"
_SID_SALT = "socket-ref-session"

Mode = Literal["scrub", "tokens_only"]

# 中继两端的形状。上游一端由 `chatshare/upstream/` 实现，浏览器一端由
# `chatshare/site/routes_ws.py` 适配。
#
# `recv()` 返回 ``str``（文本帧）、``bytes``（二进制帧）或 ``None``（对端关了）。
# **二进制帧要如实报出来，不能在这里解成字符串**：解不出就换一条路会悄悄改变内容，
# 而「这一帧是什么类型」是策略问题，策略留在本模块（见 relay）。
class Link(Protocol):
    async def send(self, data: str) -> None: ...
    async def recv(self) -> str | bytes | None: ...
    async def close(self, code: int = 1000, reason: str = "") -> None: ...


@dataclass
class Handshake:
    """上游对一个 socket 握手的应答。

    握手本身就是一次 HTTP GET + Upgrade，所以它既可能升级成功（``link`` 非空），
    也可能被上游用一个状态码拒掉（``link`` 为空）——这两种都要如实分出来，
    因为它们的记账口径不同（429 是限流，401/403 是凭据，5xx 是上游的问题）。
    """

    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    link: Link | None = None

    def outcome(self) -> Outcome:
        """交给闸口的记账口径。分类规则复用 HTTP 那条路（``client.classify``），
        不在这里另写一份——两份分类会各自漂移。

        握手失败时的响应体不参与分类（状态码与响应头已经够定性），这一条写在这里
        是为了让「为什么没有 body」有答案。
        """
        return client.classify(status=self.status, headers=self.headers)


class SocketConnector(Protocol):
    """建一条到上游 socket 的连接。

    **出口与指纹只能来自 lease**（闸口放行时给的），调用方给不了也改不了：
    这正是 `upstream/client.py` 对 HTTP 那条路的要求，socket 没有理由更松。

    网络层失败抛 :class:`chatshare.upstream.client.UpstreamNetworkError`，
    由调用方按 network_error 记账；上游明确回了一个状态码就返回
    :class:`Handshake`（``link`` 为空）——状态码是证据，不是异常。
    """

    async def connect(self, lease: Lease, url: str, *,
                      headers: Mapping[str, str]) -> Handshake: ...


# ---------------------------------------------------------------- SSRF 闸


def _upstream_ws_origin() -> str:
    """上游 socket 的源，从配置的 HTTP 源派生。

    上游从 ``ws.<主机>`` 提供 socket；在这里派生，主机名就不进代码，
    也不进我们发给浏览器的地址（浏览器只见到本域）。
    """
    host = config.settings.upstream_base.split("://", 1)[-1].split("/", 1)[0]
    if host.startswith("ws."):
        return f"wss://{host}"
    return f"wss://ws.{host}"


def upstream_origin() -> str:
    """上游的 HTTP 源，用于握手的 ``Origin`` 头（上游期待一个浏览器的源）。"""
    parsed = urlsplit(config.settings.upstream_base)
    return f"{parsed.scheme}://{parsed.netloc}"


def trusted_upstream_socket_url(value: object) -> bool:
    """只接受**配置好的上游 socket 源**，绝不放行浏览器给的地址。

    这是 SSRF 防线，不是格式校验。没有它，一份被污染的上游响应（或一次中间人）
    就能让我们的服务器带着账号的出口和指纹去连任意主机——出网方向由我们控制，
    所以「谁决定去连哪里」必须只有这一个答案。逐条检查的理由：

    * **长度与不可见字符**：``\t`` / ``\n`` / ``\r`` 会被 ``urlsplit`` 直接**剥掉**，
      而我们随后是把原字符串交给连接层（curl_cffi）去解析的。两个解析器对同一个
      字符串给出不同的主机，就是经典的 SSRF 入口。控制字符一律拒绝。
    * **scheme 必须是 wss**：``ws://`` 会让上游凭据走明文。
    * **netloc 必须与配置的源一致**：换主机就是这件事本身要防的东西。
      这一条同时挡住 ``wss://ws.chatgpt.com.attacker.test/`` 这类后缀伪装。
    * **不许有 user/password**：``wss://a@b/`` 的 netloc 与期望值不等，
      netloc 那一条其实已经挡住了；这里再列一次是**零成本的冗余**，
      因为「凭据出现在地址里」这件事本身不该由别的条件顺带保证。
    * **不许有 fragment**：fragment 不进请求。允许它，等于让两个不同的字符串
      指向同一个能力——存下来的地址和实际连的地址就不是同一个东西了。
    * **路径要以 ``/`` 开头**：只有主机、没有端点的地址不是上游会给的形状，
      拒绝它比猜一个路径安全。
    * **不许有反斜杠**：WHATWG 的解析器把 ``\\`` 当 ``/``，Python 的 ``urlsplit`` 不。
      又一个两个解析器不一致的入口，一律拒绝。
    """
    if not isinstance(value, str) or len(value) > MAX_URL_CHARS:
        return False
    if any(ord(char) < 32 for char in value):
        return False
    try:
        parsed, expected = urlsplit(value), urlsplit(_upstream_ws_origin())
    except ValueError:
        return False
    return (parsed.scheme == "wss"
            and parsed.netloc == expected.netloc
            and not parsed.username and not parsed.password
            and not parsed.fragment
            and parsed.path.startswith("/")
            and "\\" not in value)


# ---------------------------------------------------------------- 地址改写


def _ws_scheme(origin: str) -> str:
    """宣告用的 scheme 跟**浏览器所在的域**走，不跟服务端进程看到的走。

    实测生产 2026-09-14：页面是 ``https:``、宣告出去的是 ``ws:``，页面侧 7 次构造
    0 次事件——混合内容被浏览器**同步拒绝**，调用方只看到一个既不打开也不报错的
    socket，只能重试。v2 里浏览器所在的域就是聊天域本身（``chat_origins``），
    所以这里直接读它，比旧系统那套 ``x-forwarded-proto`` 猜测更硬。
    """
    return "wss" if urlsplit(origin).scheme == "https" else "ws"


def reference_url(reference: str, *, origin: str) -> str:
    """引用的完整地址。这是浏览器唯一会看到的 socket 地址。"""
    host = urlsplit(origin).netloc
    return f"{_ws_scheme(origin)}://{host}{RELAY_PATH_PREFIX}/{REF_SEGMENT}/{reference}"


async def advertised_websocket_url(db: Db, upstream_url: str, *, sid: str, owner_id: str,
                                   account_id: str, origin: str) -> str:
    """把上游宣告的 socket 地址改写成指向本站的不透明引用。

    先过 SSRF 闸，再签发引用。**顺序不能换**：先签发的话，一个被污染的上游响应
    会先在我们的库里留下一行真地址，然后才被拒绝。

    拒绝时抛 :class:`AccountUnavailable`：v2 的异常词表里没有「上游给了我们不可信的
    东西」这一类，而 HTTP 上需要的是 503（上游侧的问题、可以重试），
    这个词带来的是那个状态码（见 ``site/app.py`` 的 ``_STATUS``），
    与「这个号没有可用凭据」是同一类处境。
    """
    if not trusted_upstream_socket_url(upstream_url):
        raise AccountUnavailable("上游宣告的 socket 地址不可信，拒绝改写")
    reference = await issue(db, upstream_url, sid=sid, owner_id=owner_id,
                            account_id=account_id, origin=origin)
    return reference_url(reference, origin=origin)


# ---------------------------------------------------------------- 引用的签发与还原


@dataclass(frozen=True)
class SocketRef:
    """一个引用还原出来的东西。真地址只到这里为止，绝不进响应体。"""

    upstream_url: str
    owner_id: str
    account_id: str
    expires_at: int


async def issue(db: Db, upstream_url: str, *, sid: str, owner_id: str, account_id: str,
                origin: str) -> str:
    """签发一个引用。返回**原文**，库里存的是它的摘要。

    引用绑定三件事：签发给谁（``owner_id``）、属于哪个登录态（``sid``）、
    从哪个域签发的（``origin``）。绑定登录态是关键的一环——设备被下线之后，
    一个还没过期的引用也必须立刻失效，否则「下线这台设备」下线不了任何东西。

    有效期跟着登录态走，不是另设一个短 TTL。旧系统曾经有过 5 分钟的引用 TTL，
    结果是**重连认不出是同一个频道**（网络抖动重连一次就断），后来去掉了。
    所以：登录态还活着，引用就还活着；登录态的本职（撤销、过期、滑动续期）
    就是引用的有效期，不另设一套。
    """
    now = clock.now()

    def job(conn) -> str | None:
        row = conn.execute(
            "SELECT expires_at FROM user_sessions"
            " WHERE sid=? AND revoked_at IS NULL AND expires_at > ?",
            (sid, now),
        ).fetchone()
        if row is None:
            return None
        reference = secrets.token_urlsafe(32)
        # 顺手清过期的：签发是唯一的写入点，清理放在这里就不用再挂一个后台任务。
        conn.execute("DELETE FROM socket_refs WHERE expires_at <= ?", (now,))
        conn.execute(
            "INSERT INTO socket_refs(ref_digest, owner_id, account_id, sid_digest, origin,"
            " upstream_url, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
            (ids.digest(reference, salt=_REF_SALT), owner_id, account_id,
             ids.digest(sid, salt=_SID_SALT), origin, upstream_url, now,
             int(row["expires_at"])),
        )
        return reference

    reference = await db.run_write(job)
    if reference is None:
        raise Denied("聊天会话已失效，请重新进入。")
    return reference


async def resolve(db: Db, reference: str, *, sid: str, origin: str) -> SocketRef | None:
    """把引用还原成一个上游地址。认不出返回 None，不抛异常。

    三种认不出，对外表现必须一样（**不区分**，否则引用可以被拿来试探
    「这个引用存在吗、是发给谁的」）：没有这一行、登录态对不上、域对不上、已经过期。
    调用方对 None 的处理是明确地关掉连接（1008），不是放行。
    """
    if not reference or not sid:
        return None
    now = clock.now()

    def job(conn) -> SocketRef | None:
        # **先确认这个登录态还活着。** 引用是拿 sid 的摘要存的，摘要对不上
        # 查不到，但「摘要对得上」不等于「那个登录态还有效」——设备被下线之后
        # 摘要不变，引用却必须立刻失效（否则「下线这台设备」下线不了任何东西，
        # 而引用里带着一条能连上游的能力）。
        alive = conn.execute(
            "SELECT 1 FROM user_sessions WHERE sid=? AND revoked_at IS NULL AND expires_at>?",
            (sid, now),
        ).fetchone()
        if alive is None:
            return None
        row = conn.execute(
            "SELECT upstream_url, owner_id, account_id, expires_at FROM socket_refs"
            " WHERE ref_digest=? AND sid_digest=? AND origin=?"
            " AND created_at<=? AND expires_at>?",
            (ids.digest(reference, salt=_REF_SALT), ids.digest(sid, salt=_SID_SALT),
             origin, now, now),
        ).fetchone()
        if row is None:
            return None
        return SocketRef(row["upstream_url"], row["owner_id"], row["account_id"],
                         int(row["expires_at"]))

    return await db.run_read(job)


async def sweep_expired(db: Db) -> int:
    """清掉过期引用。后台任务调用。"""
    now = clock.now()

    def job(conn) -> int:
        cursor = conn.execute("DELETE FROM socket_refs WHERE expires_at <= ?", (now,))
        return cursor.rowcount

    return await db.run_write(job)


# ---------------------------------------------------------------- 响应改写
#
# 上游的 socket 地址出现在**三处实测过的信封**里（旧系统逐一量过）。改写只覆盖这三处，
# **不做递归的 URL 遍历**：对话正文、报告文本、widget 状态、对话/消息/研究编号都是数据，
# 把它们一起改会改坏页面。地址出现在别处的一律不动——漏改的后果是那一条链连不上，
# 改错的后果是页面坏掉，两者取前者。

_HISTORY_KINDS = ("conversation", "conversations")
_CONTROL_PATHS = ("backend-api/ecosystem/call_mcp", "backend-alt/ecosystem/call_mcp")

_CELSIUS_WS_USER_PATHS = ("backend-api/celsius/ws/user", "backend-alt/celsius/ws/user")


def _normalize(path: str) -> str:
    return path.strip("/").replace("backend-alt/", "backend-api/", 1)


async def _replace_celsius_ws_user(payload: object, *, db: Db, sid: str, owner_id: str,
                                   account_id: str, origin: str) -> bool:
    """``celsius/ws/user`` 的响应：顶层那个 ``websocket_url``。

    这是主路径：官方前端就是从它拿到地址的。字段不在就什么都不做
    （响应形状变了的话，我们要的是「这条链连不上」，不是猜一个位置去改）。
    """
    if not isinstance(payload, dict) or payload.get("websocket_url") is None:
        return False
    payload["websocket_url"] = await advertised_websocket_url(
        db, payload["websocket_url"], sid=sid, owner_id=owner_id,
        account_id=account_id, origin=origin)
    return True


async def _replace_research_control(payload: object, *, db: Db, sid: str, owner_id: str,
                                    account_id: str, origin: str) -> bool:
    """``ecosystem/call_mcp`` 的响应：``_meta`` / ``meta`` 里的 ``websocket_url``。

    两个别名都先校验完再签发——一个不合格就整体拒绝，不能出现「发了一半」。
    报告文本与结构化内容都是数据，刻意不在这次投影的范围内。
    """
    if not isinstance(payload, dict):
        return False
    controls = [payload[key] for key in ("_meta", "meta")
                if isinstance(payload.get(key), dict)
                and payload[key].get("websocket_url") is not None]
    if not controls:
        return False
    if any(not trusted_upstream_socket_url(control["websocket_url"])
           for control in controls):
        raise AccountUnavailable("上游宣告的 socket 地址不可信，拒绝改写")
    replaced: dict[str, str] = {}
    for control in controls:
        upstream = control["websocket_url"]
        if upstream not in replaced:
            replaced[upstream] = await advertised_websocket_url(
                db, upstream, sid=sid, owner_id=owner_id,
                account_id=account_id, origin=origin)
        control["websocket_url"] = replaced[upstream]
    return True


def _history_messages(payload: object) -> list:
    """父对话历史里可能装着消息的几种信封。

    见过的形状：一条消息、``messages`` 列表、``mapping`` 的节点映射。
    这不是遍历所有字段，是把「消息装在哪」列清楚。
    """
    messages: list = []
    if isinstance(payload, list):
        messages.extend(payload)
    elif isinstance(payload, dict):
        messages.append(payload)
        if isinstance(payload.get("message"), dict):
            messages.append(payload["message"])
        if isinstance(payload.get("messages"), list):
            messages.extend(payload["messages"])
        if isinstance(payload.get("mapping"), dict):
            messages.extend(node.get("message") for node in payload["mapping"].values()
                            if isinstance(node, dict))
    return messages


async def _replace_history_socket(payload: object, *, db: Db, sid: str, owner_id: str,
                                  account_id: str, origin: str) -> bool:
    """历史 JSON 里那个实测过的 SDK 能力字段。

    深度研究把 socket 地址写进消息的 ``metadata.chatgpt_sdk.tool_response_metadata``。
    只认这一个位置：同样的地址出现在 ``content.parts`` 或 ``widget_state`` 里是数据
    （是用户能看到、能引用的文本），改它会把对话内容改坏。
    """
    changed = False
    for message in _history_messages(payload):
        if not isinstance(message, dict):
            continue
        metadata = message.get("metadata")
        sdk = metadata.get("chatgpt_sdk") if isinstance(metadata, dict) else None
        control = sdk.get("tool_response_metadata") if isinstance(sdk, dict) else None
        if not isinstance(control, dict) or control.get("websocket_url") is None:
            continue
        old = control["websocket_url"]
        replacement = await advertised_websocket_url(
            db, old, sid=sid, owner_id=owner_id, account_id=account_id, origin=origin)
        if replacement != old:
            control["websocket_url"] = replacement
            changed = True
    return changed


async def rewrite_websocket_urls(content: bytes, *, path: str, sid: str, owner_id: str,
                                 account_id: str, origin: str, db: Db) -> bytes:
    """改写一个响应体里的 socket 地址。**这是 HTTP 那条路上唯一的入口。**

    按路径分派，只覆盖上面三处实测过的信封。不是 JSON（或形状不符）就原样返回，
    字节不动——认不出形状的东西硬改会把它弄坏。
    """
    normalized = _normalize(path)
    if normalized not in _CELSIUS_WS_USER_PATHS and normalized not in _CONTROL_PATHS:
        handled = False
        parts = normalized.split("/")
        if (len(parts) == 3 and parts[0] == "backend-api"
                and parts[1] in _HISTORY_KINDS and parts[2]):
            handled = True
        if not handled:
            return content
    try:
        payload = json.loads(content)
    except (ValueError, UnicodeError):
        return content
    if normalized in _CELSIUS_WS_USER_PATHS:
        changed = await _replace_celsius_ws_user(
            payload, db=db, sid=sid, owner_id=owner_id, account_id=account_id, origin=origin)
    elif normalized in _CONTROL_PATHS:
        changed = await _replace_research_control(
            payload, db=db, sid=sid, owner_id=owner_id, account_id=account_id, origin=origin)
    else:
        changed = await _replace_history_socket(
            payload, db=db, sid=sid, owner_id=owner_id, account_id=account_id, origin=origin)
    if not changed:
        return content
    rewritten = json.dumps(payload, ensure_ascii=False)
    return rewritten.encode("utf-8") if isinstance(content, bytes) else rewritten


# ---------------------------------------------------------------- 帧规则

# 出站（浏览器 → 上游）只放通观测到的 Celsius pubsub 命令形状。上游不认的东西
# 不转发：那既是把未知命令塞给上游，也是拿我们的出口去试上游的边界。
_UUID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _unique_object(items):
    """重复键直接判非法。

    ``{"type": "connect", "type": "subscribe"}`` 在两个解析器眼里是两条不同的命令。
    先解成字典会把前面那条悄悄丢掉，等于我们放行了一个自己也没看全的命令。
    """
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate pubsub field")
        result[key] = value
    return result


def _presence(command) -> bool:
    return (isinstance(command, dict) and set(command) == {"type", "state"}
            and command.get("type") == "presence"
            and command.get("state") in ("foreground", "background"))


def pubsub_batch(text: str) -> list | None:
    """白名单：只认观测到的 Celsius pubsub 命令形状，认不出返回 None。

    返回**解析好的批次**而不是布尔值：调用方接着还要按 topic_id 查归属，
    再解析一次就会出现两份「什么算合法」的判断，两份会各自漂移。

    整批一起判：一批里只要有一个不认识的信封就整批拒绝——按条放行会让
    「先发一条合法的、再夹一条别的」变成可用的绕过。
    """
    try:
        batch = json.loads(text, object_pairs_hook=_unique_object)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(batch, list):
        return None
    for item in batch:
        if (not isinstance(item, dict) or set(item) != {"id", "command"}
                or type(item["id"]) is not int):
            return None
        command = item["command"]
        if not isinstance(command, dict):
            return None
        kind = command.get("type")
        if kind == "connect":
            # 研究 iframe 不带 presence；父页面带。
            if (set(command) not in ({"type"}, {"type", "presence"})
                    or ("presence" in command and not _presence(command["presence"]))):
                return None
        elif kind == "presence":
            if not _presence(command):
                return None
        elif kind in ("subscribe", "unsubscribe"):
            allowed = {"type", "topic_id"} | ({"offset"} if kind == "subscribe" else set())
            if (not {"type", "topic_id"} <= set(command) <= allowed
                    or not isinstance(command["topic_id"], str) or not command["topic_id"]):
                return None
            if "offset" in command and type(command["offset"]) not in (str, int):
                return None
        else:
            return None
    return batch


async def topics_owned(db: Db, batch: list, *, owner_id: str) -> bool:
    """拒绝对**已知的、属于别人的**对话的订阅。

    Celsius 的 topic 信封还没有完全映射到资源归属，所以这个检查**不声称**
    「未知 topic 和收到的事件已经被隔离」——它只挡一种情况：命令里点名的编号
    能对上一条别人名下的对话。同车共用一个号，用户 A 只要知道用户 B 的对话编号，
    没有这一条就能订阅到 B 的流。
    """
    conversations = [conv_id for item in batch
                     for conv_id in _UUID.findall(item["command"].get("topic_id", ""))]
    if not conversations:
        return True

    def job(conn) -> bool:
        for conv_id in conversations:
            row = conn.execute("SELECT owner_id FROM conversations WHERE conv_id=?",
                               (conv_id,)).fetchone()
            if row is not None and row["owner_id"] != owner_id:
                return False
        return True

    return await db.run_read(job)


def filter_frame(data: str, *, mode: Mode, identity: dict) -> str:
    """清洗一帧入站文本帧。

    帧里可能有身份字段（谁在说话、这个号属于谁），和 HTTP 响应一样要过投影
    （方案 3.3）。解析不出 JSON 就原样放行——心跳、ACK 这类不是 JSON 的东西
    改了只会改坏，而身份字段不清的后果是持有者身份漏给拼车的人。

    投影过的帧会重新序列化（空白与键序变了，内容不变）：JSON 的语义由结构决定，
    上游和官方前端都不依赖字节。
    """
    if not data or len(data) > MAX_FRAME_BYTES:
        return data
    try:
        payload = json.loads(data)
    except ValueError:
        return data
    return json.dumps(scrub_value(payload, mode=mode, identity=identity),
                      ensure_ascii=False, separators=(",", ":"))


def mode_for(*, exclusive: bool) -> Mode:
    """独享不遮身份，拼车遮。凭据两种档位都清（方案 3.3）。"""
    return "tokens_only" if exclusive else "scrub"


# ---------------------------------------------------------------- 中继


@dataclass(frozen=True)
class Guard:
    """中继期间要反复核的两件事，都由 site 层提供。

    席位会因为换号、到期、故障随时变，所以这些必须在**连接活着的时候**再核，
    不能只在握手那一刻核一次——一个已经作废的连接继续转发帧，就是把别人的
    数据递给这一端。

    ``authorize`` 认不出时抛 :class:`Denied`；``topics_owned`` 回一个布尔值。
    """

    authorize: Callable[[], Awaitable[None]]
    topics_owned: Callable[[list], Awaitable[bool]]


async def relay(upstream: Link, browser: Link, *, mode: Mode, identity: dict,
                guard: Guard) -> None:
    """双向泵。**任一方向结束就整体结束。**

    留半个连接在那里，用户会看到一个永远不动的界面，比直接断开更糟——而且
    关闭码会告诉页面该重试还是该停下。

    认不出的出站帧、二进制帧一律 1008（策略违规）；复查失败也是 1008。
    上游发来二进制帧则结束中继（1011）：这个协议是文本协议，把未知字节塞给页面
    不在我们观测到的形状里，宁可断在这里。
    """
    async def to_upstream() -> None:
        while (data := await browser.recv()) is not None:
            batch = pubsub_batch(data) if isinstance(data, str) else None
            if batch is None:
                await browser.close(1008, "Unsupported socket command")
                return
            if not await guard.topics_owned(batch):
                await browser.close(1008, "Conversation not available")
                return
            await guard.authorize()
            await upstream.send(data)

    async def to_browser() -> None:
        while (data := await upstream.recv()) is not None:
            if not isinstance(data, str):
                await browser.close(1011, "Unexpected binary frame from upstream")
                return
            await guard.authorize()
            await browser.send(filter_frame(data, mode=mode, identity=identity))

    async def watch() -> None:
        """空闲的连接也要能作废：没有帧的时候，只有这个循环在核。"""
        while True:
            await asyncio.sleep(RECHECK_SECONDS)
            await guard.authorize()

    pumps = [asyncio.create_task(to_upstream()),
             asyncio.create_task(to_browser()),
             asyncio.create_task(watch())]
    try:
        done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            error = task.exception()
            if error is None:
                continue
            if isinstance(error, Denied):
                # 会话或席位没了：明确关掉，让页面重新进入，而不是继续转发。
                await browser.close(1008, "Chat session no longer available")
                continue
            raise error     # 别的一律炸出去：库出错这类不许被吞掉
    finally:
        for task in pumps:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        await upstream.close()
        await browser.close()
