"""每个上游号一套东西：连接、策略、额度、归属表。

## 为什么要有这一层

镜像里的每一样东西原来都是「这一个号」的：一个 `Gate`、一个 `Screener`、
一份额度计数器、一张归属表。多号之后它们全都变成**按号分的**，而散落
在请求路径上的 `if account == ...` 是这类改动最常见的样子——每一处都对，
但没有一处能回答「这个请求用的是哪个号」。

所以合成的动作只在这里发生一次：**给定一个账号，得到一整套它自己的东西**。

## 归属表按号分开存

席位号是按号作用域的，归属也必须跟着分：两个号上的 `seat-1` 是两个人，
而他们的对话不能共用一个账本。落盘也是分开的——`<state>/ledger/<号>.json`。
一个文件装所有号的话，A 号上的一次放座会去改 B 号也在读的那份文件。

## 额度按几份分，是这辆车的属性

`quota.Quota` 的第三个参数是「账号的额度分给几个席位」。多号之后它不是
常量：车上的上限是**车上最小的车型**（3 人车的乘客在，这辆车就按 3 份分）。
那个数字由业务站算（`accounts.quota_cap_on`），随取包一起过来。

号没说的时候（本地单号形态）退回一个固定值，那是旧行为，也是唯一说得通的
默认：这台机器上的号就是那几个席位在分。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from urllib.parse import urlsplit
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import policy, quota, screen, seats
from .ledger_sync import LedgerSync
from .accounts import Account, Accounts, AccountSourceUnavailable, settings_for
from .config import Settings
from .cookies import sensitive_name
from .upstream import Gate
from .lifetime import current

log = logging.getLogger("mirror.pool")

# 号没说额度分几份时用的值。见模块文档。
DEFAULT_SEATS = 3

# 归属表和额度计数器的文件名不能带路径分隔符。账号 id 的形状在 `seats.py`
# 里已经限死成 `[A-Za-z0-9_-]{1,64}`（它要从 cookie 里读出来），所以这里
# 不再消毒——但那一条要一直成立，不然下面这两个 f-string 就是路径拼接。
LEDGER_DIR = "ledger"
USAGE_DIR = "usage"


@dataclass
class Worker:
    """一个号的完整一套。请求进来时按号取，取不到就换一个。"""

    account_id: str
    # 这套东西是按哪一版凭据建的。业务站说版本变了（重新采过）就重建，
    # 说这个号没了（下线/移出池子）就丢掉——见 `Pool.worker`。
    version: int
    # 业务站的「服务配置」版本。凭据没换、只是补了客户端档案或换了代理时，
    # 只有这一位会动。
    binding_version: int
    binding_revision: int
    settings: Settings
    gate: Gate
    policy: policy.Policy
    screener: screen.Screener | None
    ledger: seats.SeatBook
    quota: quota.Quota
    # 「把自己认出来」那一跳（见 `Gate.prime`）。建号时挂上，**拿到这个号的每个人
    # 都先等它**——见 `Pool.worker`。
    prime: asyncio.Task | None = None


class Pool:
    """号的登记表 + 每个号那一套东西。"""

    def __init__(self, template: Settings, accounts: Accounts) -> None:
        self.template = template
        self.accounts = accounts
        self._workers: dict[str, Worker] = {}
        self._public_streams: set[asyncio.Task] = set()
        self._public_recovery = None
        self._execution_loop = None
        self._ledgers: dict[str, seats.SeatBook] = {}
        self._usages: dict[str, quota.Usage] = {}
        # 启动时把业务库那一半补进来，一个号补一次。
        self._hydrated: set[str] = set()
        self._sync = (LedgerSync(template.control_origin, template.control_key,
                                 f"{template.state_dir}/outbox.json" if template.state_dir else "")
                      if template.control_ready else None)
        self._public: Gate | None = None
        # 建一个 Worker 要 await 一次登记表。并发进来两个请求时不该建两套
        # （两套 `Gate` 就是两个 cookie 罐，而它们会互相覆盖对方的会话）。
        self._lock = asyncio.Lock()
        self._retired: list[Worker] = []
        self._cookie_owner = object()
        from .cookie_checkpoint import CheckpointWriter
        self._cookie_writer = (CheckpointWriter.acquire(template.state_dir)
                               if template.state_dir else None)
        from .public_transfers import Transfers
        self._public_transfers = Transfers(
            f'{template.state_dir}/public-transfers.json'
            if template.managed_sessions and template.state_dir else None)

    # ------------------------------------------------------------ 归属表

    def ledger(self, account_id: str) -> seats.SeatBook:
        """这个号的归属表。**同步**：`read_pass` 在验签之后要用它，
        而那条路径上没有 await 的位置。"""
        book = self._ledgers.get(account_id)
        if book is None:
            sink = (None if self._sync is None else
                    (lambda seat, conv: self._sync.claim(account_id, seat, conv)))
            book = seats.SeatBook(self._path(LEDGER_DIR, account_id), on_claim=sink)
            self._ledgers[account_id] = book
        return book

    def outcome(self, account_id: str, seat: str, ok: bool, ms: int = 0,
                detail: str = "", request_id: str = "") -> None:
        """把一次发送的结局报给业务站。没配那条通道时什么都不做。"""
        from .observability import CURRENT
        context = CURRENT.get()
        if context is not None and context.sink is not None:
            # ASGI owns the terminal send event for instrumented requests.
            # The legacy outbox has no trace/status and counted every send
            # twice, obscuring both the denominator and exception source.
            return
        if self._sync is not None:
            self._sync.outcome(account_id, seat, ok, ms, detail, request_id)

    def usage(self, account_id: str) -> quota.Usage:
        """这个号的额度计数器。每个号一份，和归属表同一个理由。

        **一个号只建一次**：它是从文件读进来的内存账本，建两次就是两本账，
        而写回队列会把其中一本的值当成总量报上去。
        """
        counted = self._usages.get(account_id)
        if counted is None:
            sink = (None if self._sync is None else
                    (lambda feature, seat, total, window:
                     self._sync.usage(account_id, seat, feature, total, window)))
            counted = quota.Usage(self._path(USAGE_DIR, account_id), on_add=sink)
            self._usages[account_id] = counted
        return counted

    def push_titles(self, account_id: str, seat: str, titles: dict[str, str]) -> None:
        """侧栏里看到的标题，写回业务站。**席位由调用方给**：`Worker` 是一个号的
        一整套东西，不知道此刻是哪一位乘客在用，而归属是按 (号, 席位) 分的。"""
        if self._sync is not None and seat != seats.OWNER:
            self._sync.titles(account_id, seat, titles)

    async def _hydrate(self, account_id: str) -> None:
        """把业务库那一半补进本地账本和计数器。**每个号一次，只补不覆盖。**

        只有完整成功才登记已恢复。失败会拒绝本次请求，下次重新恢复。
        """
        if self._sync is None or account_id in self._hydrated:
            return
        found = await self._sync.hydrate(account_id)
        if found["owned"] or found["released"] or "bindings" in found:
            self.ledger(account_id).merge(found["owned"], found["released"], found.get("bindings"))
        if found["counters"]:
            self.usage(account_id).merge(found["counters"])
        self._hydrated.add(account_id)

    def _path(self, kind: str, account_id: str) -> str:
        if not self.template.state_dir:
            # 没有状态目录 = 不落盘。测试和笔记本上是这个形态，而它的后果
            # 是重启即忘——生产上必须配，compose 里是显式的。
            return ""
        return f"{self.template.state_dir}/{kind}/{account_id}.json"

    # ------------------------------------------------------------ 每一套

    async def worker(self, account_id: str) -> Worker | None:
        """这个号的整套东西，或者 None（池子里没有它、或者它下线了）。

        None 不是错误，是一个必须被回答的答案：调用方要拒掉这个请求，
        而不是拿一个空凭据去上游试一次。

        **每一次请求都问一次登记表，这是有意的。** 登记表自己带 TTL
        （`CarpoolAccounts`），所以在 TTL 之内这一次问是内存里的一次字典查询，
        到点了才真的发一次内部调用。不这么做的后果是「把号下线」不生效：
        已经建好的那套东西会被一直用下去，而「下线」这个动作看起来做了、
        实际上要等到进程重启——**这类「看起来生效了」的失败最难查**。
        """
        self._retired = [w for w in self._retired if not w.gate._closed]
        account = await self.accounts.get(account_id)
        if account is None:
            departed = self._workers.pop(account_id, None)
            if departed is not None:
                if departed.prime and not departed.prime.done():
                    departed.prime.cancel()
                    await asyncio.gather(departed.prime, return_exceptions=True)
                departed.gate.retire()
                self._retired.append(departed)
                log.info("account %s left the pool; its connection is gone",
                         account_id)
            return None

        ready = self._workers.get(account_id)
        if (ready is not None and ready.version == account.version
                and ready.binding_version == account.binding_version
                and ready.binding_revision == account.binding_revision):
            self._lease(ready)
            await self._primed(ready)
            return ready

        await self._hydrate(account_id)
        async with self._lock:
            ready = self._workers.get(account_id)
            if (ready is not None and (account.version < ready.version
                    or account.binding_version < ready.binding_version
                    or account.binding_revision < ready.binding_revision
                    or (ready.version == account.version and ready.binding_version == account.binding_version and ready.binding_revision == account.binding_revision))):
                built = ready                                 # 等锁时别人建好了
            else:
                if ready is not None:
                    log.info("account %s: credentials v%s -> v%s, binding %s -> %s;"
                             " rebuilding", account_id, ready.version,
                             account.version, ready.binding_version,
                             account.binding_version)
                    self._retired.append(ready)
                    ready.gate.retire()
                built = self._build(account)
                # 认自己是**建号的一部分**，但挂成任务而不是在这里 await：锁是整池
                # 共用的，而这是一到两跳网络，串在锁上就是所有号一起等。
                built.prime = asyncio.create_task(built.gate.prime())
                self._workers[account_id] = built
        # 出了锁再等它——**包括等锁时拿到别人建好的那个**，否则那一位会赶在这个号
        # 认出自己之前就去取文档，而那一发上游给的是降级页。
        self._lease(built)
        await self._primed(built)
        return built

    @staticmethod
    def _lease(worker):
        owner = current.get()
        if owner is not None:
            owner.gate(worker.gate)

    @staticmethod
    async def _primed(worker: Worker) -> None:
        """共享 prime 不随单个等待者取消；失败的任务可在下一次受控重建。"""
        if worker.prime is None:
            return
        if worker.prime.done() and (worker.prime.cancelled() or worker.prime.exception() is not None):
            worker.prime = asyncio.create_task(worker.gate.prime())
        try:
            await asyncio.shield(worker.prime)
        except Exception as exc:                          # noqa: BLE001
            log.warning("account %s could not identify itself: %s",
                        worker.account_id, type(exc).__name__)

    # ------------------------------------------------------------ 公共连接

    @property
    def public_gate(self) -> Gate:
        """一个不带凭据的连接，给**公共文件**用：runner 那一份，和深研究沙箱。

        它按模板设置造，而模板在多号形态下没有凭据——所以这两条路上都不会
        有任何一个号的 cookie 或令牌出去。

        这不只是整洁：深研究沙箱是上游的一个独立应用，跑在一个第三方主机上，
        而它一直收到的是「当前那个号」的整包 cookie（`outbound_headers` 无条件
        带上罐子）。多号之后「当前那个号」根本无从谈起——沙箱请求是发到
        `<label>.<我们的域名>` 上的，席位 cookie 到不了那里——所以这里把它
        明确地变成「没有凭据」，而不是随便挑一个号。
        """
        if self._public is None:
            # **凭据一律清掉，不管模板里有没有。** 模板在单号形态下是带着凭据的
            # （它从凭据文件读），而这条连接服务的是两个第三方主机：runner 的
            # CDN，和深研究的沙箱。留着一份用不到的凭据，就等于给它们留了一条
            # 出网的捷径——而那条捷径只在「有人忘了把凭据文件挪走」时才存在，
            # 也就是最不容易被发现的时候。
            self._public = Gate(replace(self.template, cookies={},
                                        access_token="", account_id=""))
        return self._public

    def _build(self, account: Account) -> Worker:
        settings = settings_for(self.template, account)
        # Loopback fake upstreams are allowed for local protocol tests only.
        if urlsplit(settings.upstream_origin).hostname not in {"127.0.0.1", "localhost", "::1"}:
            client = settings.client
            if client is None or not all((client.device_id, client.timezone, client.locale,
                    client.platform, settings.user_agent, settings.fingerprint)) or any(
                    v is None or v <= 0 for v in (client.screen_width, client.screen_height,
                    client.viewport_width, client.viewport_height, client.pixel_ratio,
                    client.hardware_concurrency)):
                raise AccountSourceUnavailable("account identity profile missing")
            try:
                ZoneInfo(client.timezone)
            except (ZoneInfoNotFoundError, ValueError):
                raise AccountSourceUnavailable("account timezone invalid") from None
            chrome = re.fullmatch(r"chrome([0-9]+)(?:_.*)?", settings.fingerprint)
            if ((chrome and f"Chrome/{chrome[1]}." not in settings.user_agent)
                    or (settings.fingerprint.startswith("firefox") and "Firefox/" not in settings.user_agent)
                    or not (chrome or settings.fingerprint.startswith("firefox"))):
                raise AccountSourceUnavailable("account UA and TLS identity mismatch")
        checkpoint = None
        if settings.state_dir:
            from .cookie_checkpoint import AccountAlreadyServed, CheckpointJar, CheckpointWriter
            if self._cookie_writer is None:
                # `aclose()` retires the writer but a Pool can be reused to
                # re-open persistent state (tests and a reload do this).
                self._cookie_writer = CheckpointWriter.acquire(settings.state_dir)
            try:
                checkpoint = CheckpointJar(settings.cookies,settings.upstream_origin,settings.state_dir,
                                           account.account_id,account.version,account.binding_version,
                                           expires=account.cookie_expires, writer=self._cookie_writer,
                                           replace=True, owner=self._cookie_owner)
            except AccountAlreadyServed as exc:
                raise AccountSourceUnavailable(str(exc)) from None
        gate = Gate(settings)
        from . import history_budget
        history_budget.bind(self, gate, account.account_id)
        from . import upload_flow
        upload_flow.bind(self, gate, account.account_id)
        if checkpoint is not None:
            gate.jar = checkpoint
        return Worker(
            account_id=account.account_id,
            version=account.version,
            binding_version=account.binding_version,
            binding_revision=account.binding_revision,
            settings=settings,
            gate=gate,
            policy=policy.for_account(settings.plan_type, account.pool_policy),
            # **无条件启用。** 脱敏按字段名工作，不取决于初始 token 是否为空；
            # 槽位号的导出恰好是 access_token=""，以前因此完全没有筛查器。
            # 传 gate.token_now：token 刷新后替换的是当前那一枚。
            screener=screen.Screener(gate.token_now, account.account_id,
                lambda: [v for k, v in gate.jar.snapshot().items()
                         if sensitive_name(k)]),
            ledger=self.ledger(account.account_id),
            quota=quota.Quota(gate, self.usage(account.account_id),
                              account.seats or DEFAULT_SEATS),
        )

    async def start(self) -> None:
        if self._sync is not None:
            await self._sync.start()
            if self.template.managed_sessions and self._public_recovery is None:
                from .public_tasks import TaskClient, reconcile_loop
                self._public_transfers.recover(TaskClient(self._sync).finish)
                self._public_recovery = asyncio.create_task(reconcile_loop(self))
                from .task_execution import run
                self._execution_loop = asyncio.create_task(run(self))

    async def aclose(self) -> None:
        if self._execution_loop is not None:
            self._execution_loop.cancel()
            await asyncio.gather(self._execution_loop, return_exceptions=True)
            self._execution_loop = None
        if self._public_recovery is not None:
            self._public_recovery.cancel()
            await asyncio.gather(self._public_recovery, return_exceptions=True)
            self._public_recovery = None
        # Graceful shutdown drains accepted public streams before closing Gates.
        if self._public_streams:
            await asyncio.gather(*tuple(self._public_streams), return_exceptions=True)
        for worker in [*self._workers.values(), *self._retired]:
            if worker.prime and not worker.prime.done():
                worker.prime.cancel()
                await asyncio.gather(worker.prime, return_exceptions=True)
            await worker.gate.aclose()
        self._retired.clear()
        self._workers.clear()
        if self._sync is not None:
            await self._sync.aclose()
        if self._public is not None:
            await self._public.aclose()
            self._public = None
        await self.accounts.aclose()
        if self._cookie_writer is not None:
            # Reload handoff: callers drain requests before aclose; only after
            # all old Gates close may another Pool acquire these accounts.
            self._cookie_writer.release(self._cookie_owner)
            self._cookie_writer = None
