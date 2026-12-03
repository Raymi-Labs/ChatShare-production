"""池子：一个上游号一套凭据、出口和计划。

镜像曾经只有**一个**号，凭据在启动时从一个文件读进来。多号之后那件事变了：
凭据是随号走的，而号在业务库里（后台导入、按版本留痕），镜像不读业务库。
所以这里多了一层——一个号的登记表，从业务站的内部接口取。

## 为什么凭据是从业务站取的，不是镜像自己读文件

镜像不连业务库（`carpool/entry.py` 写着理由：它唯一需要知道的是「这是谁、
坐哪个位子」）。但如果凭据也只能从本地文件读，那「后台导入一个号」这件事
就没有通路——运营在后台点完，还要有人 SSH 上去放一个文件。

这一层把那条路接上：**号在后台存在，镜像就能用它**。

## 取回来的东西**缓存**，而且缓存的是「一问一答」不是「一次登录」

每个请求都去问一次业务站，是把一次本地查询变成一次跨进程往返，而它答的
东西几分钟才变一次。所以有 TTL。但 TTL 到期后**不是换个号重来**：

  * 网络不通 → 继续用缓存的那一份。一次抖动不该把所有人踢下线。
  * 404 → **丢掉**。那是「这个号已经下线了」，而它正是我们想让下线生效的路。

第二条决定了业务站那一侧的形状：它只答 `status='active'` 的号，
所以「停一个号」在几分钟内就会反映到聊天上，不需要重启镜像。

## 本地形态

`MIRROR_CONTROL` 没配时（笔记本、测试），号来自进程自己的凭据文件，
登记表里就那一个。接口是同一个，只是答案只有一条——不是另一条代码路径。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace

from curl_cffi.requests import AsyncSession, RequestsError

from .config import Settings, session_cookies
from .identity import Client, with_account_agent
from .observability import internal_headers

log = logging.getLogger("mirror.accounts")

# 取回来的一份凭据多久算旧。号本身几分钟才动一次，而这个值决定「后台点了
# 下线」到「聊天上真的进不去」之间最长有多久。
TTL_SECONDS = 300
MAX_STALE_SECONDS = 600


class AccountSourceUnavailable(RuntimeError):
    pass


class AccountSourceUnauthorized(AccountSourceUnavailable):
    pass


class AccountOwnedElsewhere(AccountSourceUnavailable):
    """另一个镜像实例正持有这个号的运行态（P0.3）。

    和"业务站抖了一下"必须分开：抖动时继续用缓存是安全的，而这个号此刻
    不归我们——继续用缓存就是用一份别人正在轮换的凭据，正是 split-brain
    的来源。所以这一类**不**回落到缓存。
    """


# 问业务站的超时。本地一跳，一秒足够；三秒不让一台忙的机器误伤。
TIMEOUT = 3.0


def _cookies_of(payload: dict) -> dict[str, str]:
    """The cookie jar and the session token, as upstream expects to receive them.

    Both, and in the same shape the single-account file path produces — the
    session token is the account, and the jar carries everything else. See
    `config.session_cookies` for what happens when only one of them is read.
    """
    cookies = {str(k): str(v) for k, v in (payload.get("jar") or {}).items() if v}
    session = session_cookies(str(payload.get("session_token_v2") or ""))
    if session:
        cookies = {k: v for k, v in cookies.items() if "session-token" not in k.lower()}
        cookies.update(session)
    return cookies


@dataclass(frozen=True)
class Account:
    """一个上游号：它怎么出网，用谁的凭据，额度按几份分。"""

    account_id: str
    plan: str = "free"
    pool_policy: str = "legacy"
    cookies: dict[str, str] = field(default_factory=dict)
    cookie_expires: dict[str, float] = field(default_factory=dict)
    user_agent: str = ""
    originator: str = ""
    access_token: str = ""
    # 出口。空 = 直连。**同一个号的所有用户必须走同一个**——一个号几分钟内
    # 从几个国家登录，是封号信号里最明显的那种。
    proxy: str | None = None
    # 额度按几份分：这辆车的上限（车上最小的车型）。0 表示业务站没说。
    seats: int = 0
    fingerprint: str = ""
    # 业务站那一侧的凭据版本。变了说明号被重新采过，缓存要换。
    version: int = 0
    # 服务配置版本（绑槽位、换代理、生成/重生成档案）。和 `version` 分开：
    # 凭据没换而档案换了的时候，体积相同但这一位必须让连接重建。
    binding_version: int = 0
    binding_revision: int = 0
    # 这个号呈现给上游的客户端。**只有已绑槽位的号才有**（凭据包带了
    # `client`）；`None` 表示没有 VM 元数据，保持原来的转发行为。
    client: Client | None = None
    # Logging v2: the slot serving this account (empty for static/local accounts).
    slot_id: str = ""
    # Chrome 进程状态：""=就绪, "idle"=待预热, "warming"=预热中, "queue"=无代理可用。
    chrome_state: str = ""

    @classmethod
    def from_json(cls, payload: dict) -> Account:
        user_agent = str(payload.get("user_agent") or "")
        return cls(
            account_id=str(payload.get("account_id") or ""),
            pool_policy=str(payload.get("pool_policy") or "legacy"),
            plan=str(payload.get("plan") or payload.get("tier") or "free").lower(),
            cookies=_cookies_of(payload),
            cookie_expires=payload.get("cookie_expires") or {},
            user_agent=user_agent,
            originator=str(payload.get("originator") or ""),
            access_token=str(payload.get("access_token") or ""),
            proxy=(str(payload.get("proxy") or "") or None),
            seats=int(payload.get("seats") or 0),
            fingerprint=str(payload.get("fingerprint") or ""),
            version=int(payload.get("version") or 0),
            binding_version=int(payload.get("binding_version") or 0),
            binding_revision=int(payload.get("binding_revision") or 0),
            slot_id=str(payload.get("slot_id") or "")[:64],
            chrome_state=str(payload.get("chrome_state") or "")[:24],
            # Only a slot-backed account carries `client`. No VM metadata
            # means `None` — and `Gate` then keeps the old behaviour.
            client=(with_account_agent(Client.from_payload(payload.get("client")),
                                       user_agent)
                    if isinstance(payload.get("client"), dict) else None),
        )


class Accounts:
    """一个号的登记表。"""

    async def get(self, account_id: str) -> Account | None:
        raise NotImplementedError

    async def request_slot(self, account_id: str) -> None:
        """通知控制面为这个号预热 Chrome 进程。默认无操作（本地/测试形态）。"""
        return None

    async def aclose(self) -> None:
        return None


class StaticAccounts(Accounts):
    """登记表就是内存里的这些。本地单号形态，以及测试。"""

    def __init__(self, accounts: list[Account]) -> None:
        self._by_id = {account.account_id: account for account in accounts}

    async def get(self, account_id: str) -> Account | None:
        return self._by_id.get(account_id)


class CarpoolAccounts(Accounts):
    """从业务站的内部接口取。见模块文档。"""

    def __init__(self, origin: str, key: str, instance_id: str = "") -> None:
        self._origin = origin.rstrip("/")
        self._key = key
        # P0.3：取凭据时带上"我是哪个实例"。业务站据此拒绝非 owner。
        # 空值 = 兼容期调用，请求体与以前完全一致。
        self._instance_id = instance_id
        self._cache: dict[str, tuple[Account, float]] = {}
        self._session: AsyncSession | None = None

    def bind_instance(self, instance_id: str) -> None:
        """由 `Pool` 在拿到稳定实例 id 之后调用。"""
        self._instance_id = instance_id

    async def get(self, account_id: str) -> Account | None:
        cached = self._cache.get(account_id)
        if cached is not None and time.monotonic() - cached[1] < TTL_SECONDS:
            return cached[0]

        try:
            answer = await self._ask(account_id)
        except AccountSourceUnauthorized:
            self._cache.pop(account_id, None)
            raise
        except AccountOwnedElsewhere:
            # 别人的号。不要把缓存当成可用凭据——那份缓存可能已经是另一个
            # 实例正在轮换的旧 token。对本地来说它此刻"不存在"。
            log.warning("account %s: another instance holds the runtime", account_id)
            return None
        except (RequestsError, AccountSourceUnavailable) as error:
            # 业务站抖了一下。**继续用缓存的那一份**——一次网络抖动不该把
            # 所有正在聊天的人踢下线，那是比「晚几分钟知道号下线了」更坏的后果。
            log.warning("account %s: carpool unreachable (%s); keeping the copy",
                        account_id, type(error).__name__)
            if cached and time.monotonic() - cached[1] < MAX_STALE_SECONDS:
                return cached[0]
            raise AccountSourceUnavailable("account state expired") from error

        if answer is None:
            # 404：这个号不在池子里了，或者已经下线。**丢掉缓存**——
            # 这正是「下线」这个动作要生效的那条路。
            if cached is not None:
                log.info("account %s is gone from the pool; dropping it", account_id)
                self._cache.pop(account_id, None)
            return None

        if cached is None or answer.version != cached[0].version:
            log.info("account %s: credentials v%s", account_id, answer.version)
        self._cache[account_id] = (answer, time.monotonic())
        return answer

    async def _ask(self, account_id: str) -> Account | None:
        if self._session is None:
            self._session = AsyncSession()
        body = {"account_id": account_id}
        if self._instance_id:
            body["instance_id"] = self._instance_id
        response = await self._session.post(
            f"{self._origin}/internal/account/credentials",
            json=body,
            headers=internal_headers(self._key),
            timeout=TIMEOUT,
        )
        if response.status_code == 404:
            return None
        if response.status_code == 409:
            # 控制面说"另有一个实例在服务这个号"。这不是 404（号还在池子里），
            # 也不是网络抖动（不该用缓存）——是这一刻我们不配拿这份凭据。
            raise AccountOwnedElsewhere("account is held by another instance")
        if response.status_code in (401, 403):
            raise AccountSourceUnauthorized("credential authority refused")
        if response.status_code != 200:
            # 403（密钥不对）也在这一类。不重试、不缓存，但要说出来——
            # 密钥配错的症状是「所有人的聊天都打不开」，而它必须一眼看得出来。
            log.warning("account %s: carpool answered %s", account_id,
                        response.status_code)
            raise AccountSourceUnavailable("credential authority unavailable")
        return Account.from_json(response.json() or {})

    async def request_slot(self, account_id: str) -> None:
        """通知控制面为这个号预热 Chrome 进程（fire-and-forget）。"""
        if self._session is None:
            self._session = AsyncSession()
        try:
            await self._session.post(
                f"{self._origin}/internal/account/request_slot",
                json={"account_id": account_id},
                headers=internal_headers(self._key),
                timeout=TIMEOUT,
            )
        except (RequestsError, AccountSourceUnavailable):
            log.warning("account %s: request_slot call failed", account_id)

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


def single_account(settings: Settings) -> Account:
    """进程自己的那一份凭据，当成池子里唯一的一个号。

    账号 id 取凭据文件里的那一个；没有就固定一个名字。它是镜像内部的标识，
    不要求是真号——但**必须稳定**：它进票据，换一个值等于所有人重新进一次。
    """
    return Account(
        account_id=settings.account_id or "local",
        plan=settings.plan_type or "free",
        cookies=dict(settings.cookies),
        user_agent=settings.user_agent,
        originator=settings.originator,
        access_token=settings.access_token,
        proxy=settings.proxy,
        seats=0,
        client=None,
    )


def registry_for(settings: Settings) -> Accounts:
    """按配置挑一个登记表。见模块文档的「本地形态」。"""
    if settings.control_ready:
        return CarpoolAccounts(settings.control_origin, settings.control_key)
    return StaticAccounts([single_account(settings)])


def settings_for(template: Settings, account: Account) -> Settings:
    """把一个号叠加到进程级设置上，得到这个号的完整设置。

    `Gate` 是按一个 `Settings` 造的，而它读的每一项要么是进程级的
    （上游地址、语言、超时），要么是这个号的（凭据、出口、计划、账号名）。
    叠加出来的那一份就是「这个号的设置」——不给 Gate 加第二条构造路径，
    免得两个地方各记一半。
    """
    return replace(
        template,
        cookies=dict(account.cookies),
        cookie_expires=account.cookie_expires,
        # The account's fixed client agent wins when there is one: self-requests
        # (token refresh, limits, probe) must introduce themselves the same way
        # proxied traffic does.
        user_agent=((account.client.user_agent if account.client is not None else "")
                    or account.user_agent or template.user_agent),
        originator=account.originator or template.originator,
        access_token=account.access_token,
        proxy=account.proxy,
        account_id=account.account_id,
        slot_id=account.slot_id,
        plan_type=account.plan,
        fingerprint=account.fingerprint,
        client=account.client,
        # The fixed client's language (zh-CN), not the browser's.
        locale=(account.client.locale if account.client is not None
                and account.client.locale else template.locale),
    )
