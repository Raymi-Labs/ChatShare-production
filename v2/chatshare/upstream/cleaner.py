"""上游适配器：释放账号前的清理与读回验证（方案 3.3 / 4.6）。

**这是全系统唯一会删上游数据的代码。** 所以纪律只有一条，写在每一处：

    先读，再写。读不通就一个字节都不许删。

这条纪律在两个方向上给出保证：

* **读接口猜错了** → 读失败 → 抛出 → 号停在「不可分配」。**没有造成任何损害。**
* **读成功、写错地方** → 下一次 ``read_back`` 读到内容 → 判「没清干净」→ 号仍然不可分配。

两条合起来就是一句：**猜错的方向永远是「安全但没清成」，不是「删错东西」。**

``clear`` 每次调用都**先读一遍**再动手，读不通（连不上、状态码不对、形状不认识）
一律抛 ``ChatShareError`` 子类，一个写请求都不发。这条性质由
``tests/rule/test_cleaner.py::test_读不通时一个写请求都不发`` 固定住。

四样东西各自对应哪个上游对象，见 :data:`_TARGETS` 上方的表。旧系统**没有实现过清理**
（整个老仓库对 ``memories`` 只有一处缓存名单），所以这里没有可照搬的写路径：接口形状
全部来自官方前端产物，逐条标注了确定程度，见 ``work/protocol-notes.md`` 第 2 节。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Awaitable, Callable, Sequence
from urllib.parse import quote

from chatshare import config
from chatshare.db import Db
from chatshare.errors import ChatShareError
from chatshare.upstream import client
from chatshare.upstream.checks import send, session_exchange
from chatshare.upstream.gate import Lease

# ---------------------------------------------------------------- 上游接口
#
# 四个目标对应的端点。每条后面的括号是证据来源：
#   [前端] = 官方前端产物里的调用（`.vscode/extensions/openai.chatgpt-*/webview`）
#   [旧码] = 老仓库里真实跑过的调用

# 记忆条目：读回来的是内容本身，所以要删。
MEMORIES_PATH = "/backend-api/memories"                                  # [前端][旧码]
# 「清空全部记忆」。官方前端在设置页用它，`delete_history` 是它自己带的选项
# （要不要连对话一起删）——**我们永远不带**：清理不碰用户的对话，
# 那是本站台账的事，也不在四样之内。
CLEAR_MEMORIES_PATH = "/backend-api/settings/clear_account_user_memory"  # [前端]
# 自定义指令（含「关于你」「怎么称呼你」「你的职业」）。旧镜像把它整个封死，
# 因为它是账号级的：真实数据属于号池里那个共享账号。                        [前端][旧码]
INSTRUCTIONS_PATH = "/backend-api/user_system_messages"
# 账号级偏好：主题、以及「参考已保存的记忆」这类开关。旧系统的内存策略就是在这里
# 读写的（`gateway/memory_policy.py`），是全仓唯一一处**验证过**的账号级偏好写入。  [前端][旧码]
SETTINGS_PATH = "/backend-api/settings/user"
SETTING_WRITE_PATH = "/backend-api/settings/account_user_setting"        # [前端][旧码]
# 个人空间：Projects 与 GPTs 在上游是**同一种对象**（官方前端删项目时读的是
# `gizmo.id`），列表走 sidebar 接口。上传的文件在文件库里，删完还要清空回收站
# ——平时「删除」只把文件挪进回收站，只有 `trash` 那一次是真的删。              [前端]
GIZMOS_PATH = "/backend-api/gizmos/snorlax/sidebar"
LIBRARY_NODES_PATH = "/backend-api/files/library/nodes"
LIBRARY_FILE_PATH = "/backend-api/files/library/files/{file_id}"
LIBRARY_TRASH_PATH = "/backend-api/files/library/trash"

# 工作区作用域头。少了它上游按「不属于任何工作区」算，读到的可能是免费工作区
# 的视图，删的也就不是这个号的东西。                                        [前端]
ACCOUNT_HEADER = "chatgpt-account-id"

# 清理请求的超时。清理是后台动作，宁可慢一点也不要半路断在一个写请求上。
CLEAN_TIMEOUT = (15.0, 30.0)

# 自定义指令那一份对象里，**属于用户内容**的字段。清掉它们就是清掉自定义指令；
# 其中 name/role 是「怎么称呼你 / 你的职业」，官方前端把它们和自定义指令放在
# 同一份对象里（`chatgpt-user-context` 模块的字段映射）。                     [前端]
INSTRUCTION_FIELDS = (
    "about_user_message", "about_model_message", "name_user_message",
    "role_user_message", "traits_model_message", "other_user_message",
    "personality_type_selection",
)

# 个性化偏好里**我们敢动**的那几个开关，以及它们的「干净」取值。
#
# 这一份清单是**封闭**的，取值的依据不是猜测：旧系统 `gateway/memory_policy.py`
# 就是这么读、这么写、这么读回验证的（`PATCH /settings/account_user_setting?
# feature=<名字>&value=false`），也是全仓唯一一处验证过的账号级偏好写入。
#
# 清单之外的东西（比如 `theme`）**不在这里读写**：我们不知道它们的「干净」值是什么，
# 乱写等于拿上一个用户的偏好去猜下一个用户该看到什么。这条边界写在这里，是因为
# 它就是「读回验证」覆盖范围的边界。                                        [旧码][前端]
PERSONALIZATION_FIELDS = (
    "m3m", "sunshine", "moonshine", "hive_referenced_in_internal_knowledge",
)

# 列表接口一页要多少条。**读不全就不许报干净**：`cursor` 还在就说明没读完，
# 读不完的清单不能拿来下「已经空了」的结论。
PAGE_LIMIT = 100


class CleanupUnavailable(ChatShareError):
    """清理读不通、或者写没被接受。

    它是 ``ChatShareError`` 的子类，所以 ``pool.release`` 会把它记成「这一项没清掉」
    并继续清下一项（多清干净一项是一项），而号在这一轮之后仍然是不可分配的。
    """


# ---------------------------------------------------------------- 出网上下文


@dataclass(frozen=True)
class _Api:
    """一次清理的出网上下文：租约 + 换好的 access token + 工作区标识。

    用 **access token（Bearer）** 而不是 cookie 走接口，和健康检查那边同一口径：
    凭据只有一处解释，出错时两条链路不会各说各话。cookie 只用在换票那一步。
    """

    lease: Lease
    base: str
    token: str
    account_id: str

    @property
    def headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.token}",
                "accept": "application/json",
                ACCOUNT_HEADER: self.account_id}

    async def send(self, method: str, path: str, *, headers: dict | None = None,
                   timeout: tuple[float, float] = CLEAN_TIMEOUT, **kwargs) -> client.Upstream:
        """出网。连不上抛 UpstreamNetworkError（也是 ChatShareError）。"""
        response = await send(self.lease, self.base, method, path, timeout=timeout,
                              headers={**self.headers, **(headers or {})}, **kwargs)
        if response is None:
            raise client.UpstreamNetworkError(f"清理请求连不上: {method} {path}")
        return response


async def _open(cleaner: "UpstreamCleaner", lease: Lease) -> _Api:
    """把一次清理要用的东西准备好：凭据 → 会话换票 → 工作区标识。

    任何一步拿不到就抛，**一个写请求都不会发出去**。工作区标识是硬要求：没有它，
    上游的读写都会落到「不属于任何工作区」的视图上，读到的空不是真的空。
    """
    creds = dict(lease.credentials)
    if not creds.get("sess"):
        raise CleanupUnavailable(f"账号 {lease.account_id} 没有官网会话凭据，无法清理")
    body = await session_exchange(lease, cleaner.base)
    token = body.get("accessToken") or body.get("access_token")
    account = body.get("account") or {}
    account_id = account.get("id") if isinstance(account, dict) else None
    if not isinstance(token, str) or not token:
        raise CleanupUnavailable("会话换不出访问令牌，无法清理")
    if not isinstance(account_id, str) or not account_id:
        raise CleanupUnavailable("会话没有给出工作区标识，无法清理")
    return _Api(lease=lease, base=cleaner.base, token=token, account_id=account_id)


def _payload(response: client.Upstream, what: str) -> dict:
    """读一个 JSON 对象应答。状态不是 2xx、或者正文不是 JSON 对象 → 抛。

    **不把「读不到」当成「已经空了」**：读接口猜错时抛出去，号停在不可分配，
    没有造成任何损害；猜错时返回空列表，就等于把上一个用户的东西留给下一个人。
    """
    if not 200 <= response.status < 300:
        raise CleanupUnavailable(f"{what}失败：上游 {response.status}")
    body = _json_object(response.body)
    if body is None:
        raise CleanupUnavailable(f"{what}失败：应答不是 JSON 对象")
    return body


def _json_object(body: bytes | None) -> dict | None:
    if not body:
        return None
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _items(body: dict, what: str) -> tuple[list[dict], bool]:
    """从一个列表应答里取条目，返回 ``(条目, 是否还有下一页)``。

    形状不认识就抛（**不按空列表兜底**）；``cursor`` 还在就把「没读完」这件事
    一路带到判定上去——读不完的清单不能用来下「已经空了」的结论。
    """
    items = body.get("items")
    if not isinstance(items, list):
        raise CleanupUnavailable(f"{what}失败：应答里没有条目列表")
    return [item for item in items if isinstance(item, dict)], bool(body.get("cursor"))


# ---------------------------------------------------------------- 四样东西


async def _read_memories(api: _Api) -> tuple[str, ...]:
    """还剩哪些记忆条目。只报**编号**，不报内容——内容正是上一个用户的隐私。"""
    body = _payload(await api.send("GET", MEMORIES_PATH), "读取记忆")
    memories = body.get("memories")
    if not isinstance(memories, list):
        raise CleanupUnavailable("读取记忆失败：应答里没有 memories 列表")
    left = []
    for index, item in enumerate(memories):
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            left.append(f"记忆 {item['id']}")
        else:
            # 形状不认识时**不跳过**：跳过等于把一个可能带着内容的条目当成不存在。
            left.append(f"记忆 #{index + 1}")
    return tuple(left)


async def _clear_memories(api: _Api) -> None:
    """一次清空整个记忆库。

    请求体固定是空对象：官方前端的 ``delete_history`` 选项是「连对话一起删」，
    清理**不碰对话**（对话是本站台账的事，也不在要清的四样里）。
    """
    response = await api.send("DELETE", CLEAR_MEMORIES_PATH, json_body={},
                              headers={"content-type": "application/json"})
    _payload(response, "清空记忆")


async def _read_instructions(api: _Api) -> tuple[str, ...]:
    """还剩哪些自定义指令字段是**有内容**的。只报字段名，不报字段值。"""
    body = _payload(await api.send("GET", INSTRUCTIONS_PATH), "读取自定义指令")
    present = [name for name in INSTRUCTION_FIELDS if name in body]
    if not present:
        # 一个认识的字段都没有 = 这份应答不是我们以为的那个对象。抛，
        # 而不是报告「什么都没有」——那正是「读错了却看起来干净」的样子。
        raise CleanupUnavailable("读取自定义指令失败：应答形状不认识")
    return tuple(name for name in present
                 if isinstance(body.get(name), str) and body[name].strip())


async def _clear_instructions(api: _Api) -> None:
    """把自定义指令里所有有内容的字段清空。

    请求体是**读回来的那一份对象改字段**：上游那一侧只需要这些键，多发的键
    （``object`` / ``disabled_tools`` 这类描述性字段）不是我们该重写的东西。
    """
    body = _payload(await api.send("GET", INSTRUCTIONS_PATH), "读取自定义指令")
    patch = {name: "" for name in INSTRUCTION_FIELDS if name in body}
    if "enabled" in body:
        patch["enabled"] = False
    response = await api.send("PATCH", INSTRUCTIONS_PATH, json_body=patch,
                              headers={"content-type": "application/json"})
    _payload(response, "清空自定义指令")


async def _read_personalization(api: _Api) -> tuple[str, ...]:
    """还剩哪些个性化开关**不是干净的取值**。

    只看 :data:`PERSONALIZATION_FIELDS` 这一份封闭清单（见那里的注释）。
    """
    body = _payload(await api.send("GET", SETTINGS_PATH), "读取个性化偏好")
    settings = body.get("settings")
    if not isinstance(settings, dict):
        raise CleanupUnavailable("读取个性化偏好失败：应答里没有 settings 对象")
    return tuple(name for name in PERSONALIZATION_FIELDS
                 if name in settings and settings[name] is not False)


async def _clear_personalization(api: _Api) -> None:
    """把清单里没有关掉的开关关掉。

    写法和旧系统 ``gateway/memory_policy.py`` 逐字一致：PATCH + 查询参数，没有请求体。
    这是全仓唯一一处**被读回验证过**的账号级偏好写入。
    """
    body = _payload(await api.send("GET", SETTINGS_PATH), "读取个性化偏好")
    settings = body.get("settings")
    if not isinstance(settings, dict):
        raise CleanupUnavailable("读取个性化偏好失败：应答里没有 settings 对象")
    for name in PERSONALIZATION_FIELDS:
        if name not in settings or settings[name] is False:
            continue
        path = f"{SETTING_WRITE_PATH}?feature={quote(name, safe='')}&value=false"
        response = await api.send("PATCH", path)
        # 写必须是 200 才继续：被拒还往下走，等于把一次没生效的清理记成做过了。
        _payload(response, f"关闭偏好 {name}")


async def _read_workspace(api: _Api) -> tuple[str, ...]:
    """还剩哪些个人空间内容：GPTs（含 Projects，它们在上游是同一种对象）与文件库文件。

    读不全就**不报干净**：两个列表任一还在翻页，就把「没枚举完」本身记为剩余，
    宁可让号停着等人看，也不要拿一份读了一半的清单下「已经空了」的结论。
    """
    left: list[str] = []

    gizmos, more = _items(
        _payload(await api.send("GET", f"{GIZMOS_PATH}?owned_only=true&limit={PAGE_LIMIT}"),
                 "读取个人空间（GPTs/Projects）"),
        "读取个人空间（GPTs/Projects）")
    for item in gizmos:
        gizmo = item.get("gizmo")
        gizmo_id = gizmo.get("id") if isinstance(gizmo, dict) else item.get("id")
        left.append(f"GPT/Project {gizmo_id if isinstance(gizmo_id, str) else '(编号读不到)'}")
    if more:
        left.append("GPT/Project 列表没读完（还有下一页）")

    nodes, more = _items(
        _payload(await api.send("GET", f"{LIBRARY_NODES_PATH}?include_files=true"
                                       f"&limit={PAGE_LIMIT}"),
                 "读取个人空间（文件库）"),
        "读取个人空间（文件库）")
    for node in nodes:
        node_id = node.get("id") if isinstance(node.get("id"), str) else "(编号读不到)"
        left.append(f"文件 {node_id}")
    if more:
        left.append("文件库列表没读完（还有下一页）")

    return tuple(left)


async def _clear_workspace(api: _Api) -> None:
    """逐个删掉 GPTs/Projects 与文件库文件，最后清空回收站。

    顺序有意义：删文件平时只是挪进回收站，**只有 ``trash`` 那一次是真的删**。
    先删完再清空，中间不留一个「删过但还在回收站里躺着」的窗口。
    """
    gizmos, more = _items(
        _payload(await api.send("GET", f"{GIZMOS_PATH}?owned_only=true&limit={PAGE_LIMIT}"),
                 "读取个人空间（GPTs/Projects）"),
        "读取个人空间（GPTs/Projects）")
    if more:
        # 没读完就动手，会删掉一部分、留下另一部分，而且下一轮读到的还是「没读完」。
        # 宁可这一轮什么都不删：号本来就不可分配，多等一轮没有代价。
        raise CleanupUnavailable("个人空间列表没读完，这一轮不删")
    for item in gizmos:
        gizmo = item.get("gizmo")
        gizmo_id = gizmo.get("id") if isinstance(gizmo, dict) else item.get("id")
        if not isinstance(gizmo_id, str) or not gizmo_id:
            # 编号读不到就不猜：删错一个 GPT 是删掉别人做的东西。
            raise CleanupUnavailable("个人空间里有一条读不出编号，这一轮不删")
        _payload(await api.send("DELETE", f"/backend-api/gizmos/{quote(gizmo_id, safe='')}"),
                 "删除 GPT/Project")

    nodes, more = _items(
        _payload(await api.send("GET", f"{LIBRARY_NODES_PATH}?include_files=true"
                                       f"&limit={PAGE_LIMIT}"),
                 "读取个人空间（文件库）"),
        "读取个人空间（文件库）")
    if more:
        raise CleanupUnavailable("文件库列表没读完，这一轮不删")
    for node in nodes:
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id:
            raise CleanupUnavailable("文件库里有一条读不出编号，这一轮不删")
        path = LIBRARY_FILE_PATH.format(file_id=quote(node_id, safe=""))
        _payload(await api.send("DELETE", path), "删除文件库文件")

    # 清空回收站。这一步会把回收站里**所有**东西删掉，包括上一个用户自己删掉的
    # 那些——本来就是要清走的，留着只会进下一个人眼里。
    _payload(await api.send("DELETE", LIBRARY_TRASH_PATH), "清空回收站")


# 目标 → (读, 清)。清单本身在 ``pool.release.CLEANUP_TARGETS``，这里只是它的实现表；
# 多一个键或少一个键都会被 test_cleaner 里那条「四样都在」的测试挡住。
_Reader = Callable[[_Api], Awaitable[tuple[str, ...]]]
_Clearer = Callable[[_Api], Awaitable[None]]

_TARGETS: dict[str, tuple[_Reader, _Clearer]] = {
    "memories": (_read_memories, _clear_memories),
    "instructions": (_read_instructions, _clear_instructions),
    "personalization": (_read_personalization, _clear_personalization),
    "workspace": (_read_workspace, _clear_workspace),
}


# ---------------------------------------------------------------- 适配器


class UpstreamCleaner:
    """``pool.release.AccountCleaner`` 的实现。

    ``db`` 不传就按 ``config.settings.db_path`` 自己建一个连接外壳（分层要求：本层
    不能引用 ``pool``，所以读凭据这条路走不了 ``pool.accounts``）。生产装配点是
    ``ops/scheduler.start``，那里调的是无参构造。
    """

    def __init__(self, db: Db | None = None) -> None:
        self._db = db

    @property
    def base(self) -> str:
        return config.settings.upstream_base.rstrip("/")

    def database(self) -> Db:
        if self._db is None:
            self._db = Db(config.settings.db_path)
        return self._db

    async def clear(self, lease: Lease, target: str) -> None:
        """清掉这一项。

        **先读再写**：读不通（连不上、状态码不对、形状不认识）就抛，
        一个写请求都不发。读通了、而且本来就已经干净，就不再写——每一次写都是一次
        真实的上游改动，没有必要不写。
        """
        reader, clearer = _spec(target)
        api = await _open(self, lease)
        if not await reader(api):
            return                       # 已经干净：读通了，不用写
        await clearer(api)

    async def read_back(self, lease: Lease, target: str) -> Sequence[object]:
        """读回来看还剩什么。空序列表示已经干净。

        **读不通一律抛，绝不返回空序列**——「读不到」和「已经空了」是两件相反的事，
        而这里把它们搞混的代价是把上一个用户的东西留给下一个人。
        """
        reader, _ = _spec(target)
        return await reader(await _open(self, lease))


def _spec(target: str) -> tuple[_Reader, _Clearer]:
    try:
        return _TARGETS[target]
    except KeyError:
        # 不认识的清理目标：宁可明确失败，也不要静默当成「已经清干净了」。
        raise CleanupUnavailable(f"不认识的清理目标: {target!r}") from None
