"""Work's fixed 20% share of each rolling usage window.

The rule is deliberately not the feature split above it: upstream reports Work
as a percentage, so there is no number to divide, and each seat gets a fixed
20% rather than the account's remaining amount divided by occupancy. The
estimate is `sends * percent-per-message`, where the percentage comes from
observed `used_percent` deltas and cold start is 1%/message.

Both halves matter: the estimate governs whether a Work send is refused, and a
degraded usage endpoint must never mean "unlimited".
"""
from __future__ import annotations

import pytest
import pytest_asyncio
import httpx

from mirror import quota
from mirror.accounts import Account, StaticAccounts
from mirror.app import create_app
from mirror.config import Settings
from mirror.pool import Pool
from tests.conftest import ACCOUNT, as_seat
from tests.fake_upstream import FakeUpstream

FUTURE = 4102444800
WORK_SEND = {"messages": [], "conversation_origin": "tpp"}


def usage(primary: float = 0.0, secondary: float = 0.0,
          primary_reset: float = FUTURE, secondary_reset: float = FUTURE) -> dict:
    return {"rate_limit": {
        "primary_window": {"used_percent": primary, "reset_at": primary_reset},
        "secondary_window": {"used_percent": secondary, "reset_at": secondary_reset},
    }}


# ---------------------------------------------------------------------------
# The counter, without HTTP.
# ---------------------------------------------------------------------------


def test_cold_start_allows_twenty_and_refuses_the_twenty_first():
    """No observed window yet: 1%/message, 20% share. The twentieth send is
    allowed, the twenty-first is not, and the retry is a fixed conservative
    number because there is no reset moment to promise."""
    state = quota.WorkUsage("")
    for _ in range(20):
        state.record("seat-1")
    assert state.check("seat-1", now=1000) is None
    state.record("seat-1")
    over = state.check("seat-1", now=1000)
    assert over is not None
    assert over[1] == quota.WORK_FIXED_RETRY_SECONDS


def test_one_seats_sends_do_not_shrink_another():
    state = quota.WorkUsage("")
    for _ in range(21):
        state.record("seat-1")
    assert state.check("seat-1", now=1000) is not None
    assert state.check("seat-2", now=1000) is None


def test_a_window_reset_restores_the_seat():
    """Each window resets on its own schedule. Once both have passed their
    `reset_at`, the seat's consumption is measured from the new baseline."""
    state = quota.WorkUsage("")
    for _ in range(21):
        state.record("seat-1")
    state.observe(usage(primary_reset=1005, secondary_reset=1010), now=1000)
    assert state.check("seat-1", now=1000) is not None
    # Both windows are now past their reset moment — and still inside the
    # 30-minute freshness bound, so the reset (not the cold cap) is what
    # restores the seat.
    assert state.check("seat-1", now=1011) is None


def test_percent_per_message_is_a_sliding_average_of_observed_deltas():
    """Two percent used across one send is 2%/message; ten more sends then
    cross the 20% share at eleven, not twenty-one."""
    state = quota.WorkUsage("")
    state.observe(usage(primary=0, secondary=0), now=100)
    state.record("seat-1")
    state.observe(usage(primary=2, secondary=2), now=200)
    for _ in range(10):
        state.record("seat-1")
    over = state.check("seat-1", now=300)
    assert over is not None, "11 发 × 2% 已经超过 20%"


def test_a_usage_window_older_than_thirty_minutes_falls_back_to_the_cap():
    """Unreachable is not unlimited: the last known value is kept, and once it
    is 30 minutes old the seat rides the conservative 1%/message cap."""
    state = quota.WorkUsage("")
    state.observe(usage(), now=100)
    for _ in range(21):
        state.record("seat-1")
    assert state.check("seat-1", now=100 + 1799) is not None
    # Still the same answer after the window goes stale — just from the cap.
    assert state.check("seat-1", now=100 + 1801) is not None


def test_an_unreadable_answer_keeps_the_last_known_window():
    state = quota.WorkUsage("")
    assert state.observe(usage(primary=5), now=100) is True
    assert state.observe({"not": "a usage body"}, now=200) is False
    assert state._windows["primary_window"]["used_percent"] == 5


# ---------------------------------------------------------------------------
# The HTTP surface.
# ---------------------------------------------------------------------------


async def _work_rig(tmp_path, *, enforce: bool):
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin,
        proxy=None,
        cookies={},
        user_agent="WorkQuota/1.0",
        originator="chatgpt.com",
        access_token="test-token",
        account_id=ACCOUNT,
        plan_type="plus",
        state_dir=str(tmp_path),
        work_quota_enforce=enforce,
    )
    pool = Pool(settings, StaticAccounts([Account(ACCOUNT, plan="plus", seats=3)]))
    app = create_app(pool)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://mirror.test",
                                 headers=as_seat("owner")) as client:
        worker = await pool.worker(ACCOUNT)
        try:
            yield client, pool, worker, upstream
        finally:
            await pool.aclose()
    await upstream.stop()


@pytest_asyncio.fixture
async def work(tmp_path):
    """Enforcement on: the refusal behaviour as it was before the switch."""
    async for rig in _work_rig(tmp_path, enforce=True):
        yield rig


@pytest_asyncio.fixture
async def work_unenforced(tmp_path):
    """The default: counted and polled, never refused."""
    async for rig in _work_rig(tmp_path, enforce=False):
        yield rig


def test_enforcement_is_off_unless_the_environment_turns_it_on():
    assert Settings(upstream_origin="x", proxy=None, cookies={}, user_agent="",
                    originator="", access_token="", account_id="",
                    plan_type="").work_quota_enforce is False


async def test_unenforced_seat_over_the_share_is_not_refused_and_still_counted(
        work_unenforced):
    client, _, worker, upstream = work_unenforced
    for _ in range(21):
        worker.quota.work_record("seat-1")
    # The estimate itself still says "over": counting was not switched off.
    assert worker.quota._work.check("seat-1") is not None

    response = await client.post("/backend-api/f/conversation", json=WORK_SEND,
                                 headers=as_seat("seat-1"))
    assert response.status_code == 200, "未开启强制时不应拦截"
    assert worker.quota._work._sends.get("seat-1") == 22, "放行后仍要计数"
    assert upstream.work_usage_calls == 1, "未开启强制时仍要轮询"


async def test_a_work_send_over_the_cap_is_refused_with_retry_after(work):
    client, _, worker, _ = work
    for _ in range(21):
        worker.quota.work_record("seat-1")

    response = await client.post("/backend-api/f/conversation", json=WORK_SEND,
                                 headers=as_seat("seat-1"))
    assert response.status_code == 429
    body = response.json()
    assert body["detail"] == "本席位额度已用完"
    assert body["retry_after"] > 0
    assert response.headers["retry-after"] == str(body["retry_after"])


async def test_another_seat_is_unaffected_by_the_refusal(work):
    client, _, worker, _ = work
    for _ in range(21):
        worker.quota.work_record("seat-1")

    assert (await client.post("/backend-api/f/conversation", json=WORK_SEND,
                              headers=as_seat("seat-1"))).status_code == 429
    allowed = await client.post("/backend-api/f/conversation", json=WORK_SEND,
                                headers=as_seat("seat-2"))
    assert allowed.status_code == 200, "另一个席位被牵连"


async def test_normal_chat_is_not_throttled(work):
    """Work shares the send path with chat; only the Work markers are charged.
    A chat send after the seat is over its Work cap still goes through."""
    client, _, worker, _ = work
    for _ in range(21):
        worker.quota.work_record("seat-1")

    assert (await client.post("/backend-api/f/conversation", json=WORK_SEND,
                              headers=as_seat("seat-1"))).status_code == 429
    chat = await client.post("/backend-api/f/conversation",
                             json={"messages": [{"content": "hi"}]},
                             headers=as_seat("seat-1"))
    assert chat.status_code == 200, "普通聊天被 Work 的额度拦住了"


async def test_an_unreachable_usage_endpoint_degrades_and_never_unlimits(work):
    client, _, worker, upstream = work
    for _ in range(21):
        worker.quota.work_record("seat-1")
    upstream.fail_next("/backend-api/wham/usage", 500, "Boom")

    response = await client.post("/backend-api/f/conversation", json=WORK_SEND,
                                 headers=as_seat("seat-1"))
    assert response.status_code == 429, "usage 不可达不能变成无限"
    # The forced 500 is answered before the counting branch, so zero calls
    # proves the endpoint was never asked a second time either.
    assert upstream.work_usage_calls == 0


async def test_the_usage_endpoint_is_polled_once_per_window(work):
    client, _, _, upstream = work
    await client.post("/backend-api/f/conversation", json=WORK_SEND,
                      headers=as_seat("seat-1"))
    first = upstream.work_usage_calls
    assert first == 1
    await client.post("/backend-api/f/conversation", json=WORK_SEND,
                      headers=as_seat("seat-1"))
    assert upstream.work_usage_calls == first, "一分钟内重复轮询"
