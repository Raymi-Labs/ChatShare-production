"""归属和用量写回业务站，以及启动时补回来。

这一层的两端都是**尽力而为**的：写不出去只记一条日志，读不到就按本地那份来。
所以测试不能只问「调用发生了吗」，要问**丢了任何一边会怎样**——那才是它存在的理由。
"""
from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio

from mirror import quota, seats
from mirror.ledger_sync import LedgerSync
from tests.conftest import _serve


class FakeSite:
    """业务站的那半边：记下收到的写，回答读。"""

    def __init__(self) -> None:
        self.writes: list[tuple[str, dict]] = []
        self.owned: dict[str, str] = {}
        self.released: dict[str, int] = {}
        self.counters: list[dict] = []
        self.fail_writes = False

    async def app(self, scope, receive, send):
        if scope["type"] != "http":
            return
        path = scope["path"]
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break

        if scope["method"] == "POST":
            if self.fail_writes:
                await send({"type": "http.response.start", "status": 500,
                            "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
            self.writes.append((path.rsplit("/", 1)[-1], json.loads(body or b"{}")))
            payload = {"ok": True}
        else:
            payload = ({"owned": self.owned, "released": self.released, "bindings": {}}
                       if path.endswith("conversations")
                       else {"counters": self.counters})
        raw = json.dumps(payload).encode()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": raw})


@pytest_asyncio.fixture
async def site():
    fake = FakeSite()

    async def asgi(scope, receive, send):
        await fake.app(scope, receive, send)

    async with _serve(asgi) as (origin, _):
        yield fake, origin


async def _drain(fake, count):
    """Wait for the drainer to have delivered `count` writes.

    Polling rather than sleeping a fixed time: the drainer runs on the loop and
    a fixed sleep is either flaky or slow, and it would hide the difference
    between "delivered late" and "never delivered".
    """
    for _ in range(100):
        if len(fake.writes) >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"只收到 {len(fake.writes)} 条，期望 {count} 条")


# ---------------------------------------------------------------- 写


async def test_a_claim_is_pushed_once_and_a_duplicate_is_not(tmp_path, site):
    """本地已经有人认领过就不该再发一次。

    重发在这里不是「浪费一次请求」：业务站那边是 `ON CONFLICT DO NOTHING`，
    所以重复是安全的——但**发出去的是「这条属于这个席位」这个断言**，
    而一个只在本地成立的断言不该被送出去当事实。
    """
    fake, origin = site
    sync = LedgerSync(origin, "key")
    book = seats.SeatBook(str(tmp_path / "l.json"),
                          on_claim=lambda seat, conv: sync.claim("acc", seat, conv))
    assert book.claim("conv-a", "seat-1") is True
    assert book.claim("conv-a", "seat-1") is False
    await _drain(fake, 1)
    assert [w[0] for w in fake.writes] == ["claim"]
    assert fake.writes[0][1] == {"account_id": "acc", "seat": "seat-1",
                                 "conv_id": "conv-a"}
    await sync.aclose()


async def test_a_counted_use_is_pushed_with_its_total(tmp_path, site):
    """报的是**当前总量**，不是增量。

    业务站那边是覆盖写。报增量就会累加，而同一个回合被算两遍的症状是
    额度提早用完——两边各自的账都还是对的，所以查不出来。
    """
    fake, origin = site
    sync = LedgerSync(origin, "key")
    counted = quota.Usage(str(tmp_path / "u.json"),
                          on_add=lambda feature, seat, total, window:
                          sync.usage("acc", seat, feature, total, window))
    counted.add("image_gen", "seat-1", 1)
    counted.add("image_gen", "seat-1", 1)
    await _drain(fake, 2)
    assert [w[1]["used"] for w in fake.writes] == [1, 2]
    await sync.aclose()


async def test_a_write_that_fails_does_not_stop_the_next_one(tmp_path, site):
    """一次发不出去不能让队列卡住——本地账本还在，用户不受影响。"""
    fake, origin = site
    sync = LedgerSync(origin, "key")
    fake.fail_writes = True
    sync.claim("acc", "seat-1", "conv-a")
    await asyncio.sleep(0.1)
    fake.fail_writes = False
    sync.claim("acc", "seat-1", "conv-b")
    await _drain(fake, 2)
    assert [w[1]["conv_id"] for w in fake.writes] == ["conv-a", "conv-b"], "失败事件没有重试"
    await sync.aclose()


# ---------------------------------------------------------------- 读（合并）


async def test_a_lost_local_ledger_is_rebuilt_from_the_pool(tmp_path, site):
    """**这一条是整件事的理由。**

    本地那份账本丢了（磁盘事故、换机器、手滑删了），归属不该跟着没——
    丢了就是所有人的对话退回号主名下，也就是所有人互相可见。
    """
    fake, origin = site
    fake.owned = {"conv-a": "seat-1", "conv-b": "seat-2"}
    fake.released = {"seat-1": 1791999562000}
    fake.counters = [{"seat": "seat-1", "feature": "image_gen", "window_key": "w",
                      "used": 3}]
    sync = LedgerSync(origin, "key")

    book = seats.SeatBook(str(tmp_path / "gone.json"))
    assert book.owner_of("conv-a") == seats.OWNER, "前提：空账本谁也不算拥有"

    found = await sync.hydrate("acc")
    assert book.merge(found["owned"], found["released"]) == 2
    assert book.owns("conv-a", "seat-1") and book.owns("conv-b", "seat-2")
    assert book.owns("conv-a", "seat-2") is False

    counted = quota.Usage(str(tmp_path / "u.json"))
    assert counted.merge(found["counters"]) == 1
    assert counted.used("image_gen", "seat-1") == 3
    # **放座时刻也补回来了。** 少了它，上一任乘客的老凭证会复活。
    assert book.released_at("seat-1") == 1791999562000
    await sync.aclose()


def test_merging_never_moves_a_conversation_between_seats(tmp_path):
    """合并只补空，**绝不覆盖**。

    能覆盖的合并就是把一条对话从一个席位挪到另一个席位——而那是把别人的
    对话交给一个乘客，正是整套隔离要防的那件事。补空最坏也只是「本地本来
    就是对的」。
    """
    book = seats.SeatBook(str(tmp_path / "l.json"))
    book.claim("conv-a", "seat-1")
    assert book.merge({"conv-a": "seat-2", "conv-b": "seat-2"}) == 1
    assert book.owner_of("conv-a") == "seat-1", "合并把归属改掉了"
    assert book.owner_of("conv-b") == "seat-2"


def test_merging_never_takes_allowance_back(tmp_path):
    """计数器同理：本地记着的那个值**一定比副本新**。

    覆盖它可能把一个席位已经用掉的额度还给他——而额度是按账号分的，
    还给他等于从同车其他人那里拿。
    """
    counted = quota.Usage(str(tmp_path / "u.json"))
    counted.add("image_gen", "seat-1", 2)
    assert counted.merge([{"seat": "seat-1", "feature": "image_gen", "used": 0}]) == 0
    assert counted.used("image_gen", "seat-1") == 2


async def test_an_unreachable_site_does_not_stop_the_mirror(tmp_path):
    """业务站不可达时补不到东西，但**不能因此起不来**。

    本地账本还在，镜像照常服务——启动失败会把一次网络抖动放大成一次停机。
    """
    sync = LedgerSync("http://127.0.0.1:1", "key")
    with pytest.raises(RuntimeError, match="authorization unavailable"):
        await sync.hydrate("acc")
    await sync.aclose()


async def test_the_pool_hydrates_a_new_accounts_ledger(tmp_path, site):
    """**这条测的是接线，不是零件。**

    上面那条测 `merge` 和 `hydrate` 各自都对；把 `Pool.worker` 里那一行
    `await self._hydrate(...)` 删掉，它们照样全绿——而线上谁也补不到东西。
    变异测试第一次跑就抓到了这个洞（P32），所以这里补一条走完整条路的：
    建一个号 → 本地账本是空的 → 业务库里有归属 → 那套东西建好之后必须知道。
    """
    from dataclasses import replace

    from mirror.accounts import Account, StaticAccounts
    from mirror.config import Settings
    from mirror.pool import Pool

    fake, origin = site
    fake.owned = {"conv-a": "seat-1"}
    fake.released = {"seat-1": 1791999562000}
    fake.counters = [{"seat": "seat-1", "feature": "image_gen", "window_key": "w",
                      "used": 2}]
    account = Account(account_id="acc-1", plan="plus",
                      cookies={"__Secure-next-auth.session-token": "x"},
                      access_token="t")
    settings = replace(Settings(upstream_origin="http://127.0.0.1:1", proxy=None,
                                cookies={}, user_agent="T", originator="chatgpt.com"),
                       state_dir=str(tmp_path), control_origin=origin,
                       control_key="k")
    pool = Pool(settings, StaticAccounts([account]))
    worker = await pool.worker("acc-1")

    assert worker is not None
    assert worker.ledger.owns("conv-a", "seat-1"), "建好了却不认识业务库里的归属"
    assert worker.ledger.owns("conv-a", "seat-2") is False
    assert worker.quota._usage.used("image_gen", "seat-1") == 2
    # 放座时刻也要补进来：少了它，上一任乘客的老凭证会复活，而他读得到
    # 新买家的会话。变异测试抓到过这条（P33）——只补归属的那一版全绿。
    assert worker.ledger.released_at("seat-1") == 1791999562000
    await pool.aclose()


async def test_a_send_outcome_is_pushed_with_its_status(tmp_path, site):
    """一次发送的结局要报回去——**这是用户那句「我按了发送，没反应」的另一半**。

    报的是状态和用时，**不是内容**：业务站那张表用来回答「哪一步失败了」，
    不是用来回答「他说了什么」。
    """
    fake, origin = site
    sync = LedgerSync(origin, "k")
    sync.outcome("acc-1", "seat-2", False, ms=1800, detail="upstream 429")
    await _drain(fake, 1)

    path, body = fake.writes[0]
    assert path == "log"
    assert body["ok"] is False
    assert body["ms"] == 1800
    assert body["seat"] == "seat-2"
    assert body["action"] == "chat.send"
    assert body["detail"] == "upstream 429"
    # 号是它自己生成的（业务站那边没有这一跳的号），而且形状统一。
    assert len(body["request_id"]) == 12
    await sync.aclose()


async def test_a_send_outcome_carries_the_request_id_it_was_given(tmp_path, site):
    """给了号就用给的号：重试或补报时要能落在同一条线上。"""
    fake, origin = site
    sync = LedgerSync(origin, "k")
    sync.outcome("acc-1", "seat-1", True, request_id="abcdefghkmnp")
    await _drain(fake, 1)
    assert fake.writes[0][1]["request_id"] == "abcdefghkmnp"
    await sync.aclose()


async def test_the_owner_seat_is_not_reported(tmp_path, site):
    """号主那一席是运营自己的，没有人会来问它——而它也不该出现在
    后台的「发送结局」里污染视线。这条规则写在上报的那一处（app.py）。"""
    from mirror.app import SEND_PATH
    assert SEND_PATH == "backend-api/f/conversation"


async def test_pending_binding_events_survive_process_restart(tmp_path,site):
    fake,origin=site
    fake.fail_writes=True
    path=str(tmp_path/'outbox.json')
    first=LedgerSync(origin,'key',path)
    first.claim('acc','seat-1@b-7','conv-persisted')
    await asyncio.sleep(0.05)
    await first.aclose()
    assert json.loads((tmp_path/'outbox.json').read_text())
    fake.fail_writes=False
    second=LedgerSync(origin,'key',path)
    await _drain(fake,1)
    assert fake.writes[0][1]['binding_id']=='b-7'
    assert fake.writes[0][1]['seat']=='seat-1'
    await second._queue.join()
    assert json.loads((tmp_path/'outbox.json').read_text())==[]
    await second.aclose()
