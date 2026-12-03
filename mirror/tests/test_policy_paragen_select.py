"""The parallel-answer picker's submit step must reach upstream.

Measured 2026-11-23 on the commercial production mirror: a passenger clicked
「我更喜欢这个选项」 on a conversation that had rendered two candidate answers,
and the page answered with the red line 「无法保存你的选择。请重试。」

`safe.access` in that mirror shows the cause and rules out the neighbouring
explanations:

    02:36:55  GET  /backend-api/conversations/6b02923b-...  200
    02:36:57  GET  /backend-api/conversation/6b02923b-...   200
    02:37:00  POST /backend-api/paragen_submission          403
    02:37:04  POST /backend-api/paragen_submission          403
    02:37:06  POST /backend-api/paragen_submission          403
    02:37:26  POST /backend-api/paragen_submission          403
    02:37:27  POST /backend-api/paragen_submission          403

The conversation read fine; only the submit was refused, and it was refused by
this mirror (upstream never saw it). So the fix belongs in the whitelist, and it
has to be the exact path: the `paragen_` family has other members nobody has
measured, and a prefix would hand them over too.
"""
import json

import pytest
from starlette.datastructures import QueryParams

from mirror import policy
from tests.test_multi import ACCOUNT, _serve_client, seat, two  # noqa: F401  (fixture)

PATH = '/backend-api/paragen_submission'


def test_paragen_submission_is_allowed_on_paid_plans():
    for plan in (policy.PLUS, policy.PRO):
        assert plan.match("backend-api/paragen_submission", "POST") == "候选答案选择"


def test_paragen_submission_stays_closed_on_free():
    # Parallel answers are a paid surface; the free row was never walked for it.
    assert policy.FREE.match("backend-api/paragen_submission", "POST") is None


def test_unmeasured_paragen_siblings_stay_closed():
    for path in (
        "backend-api/paragen_submission_status",
        "backend-api/paragen_submissions",
        "backend-api/paragen_submission/history",
    ):
        assert policy.PLUS.match(path, "POST") is None, path


def test_neighbouring_closed_families_are_unchanged():
    # The widening must not leak into the account-control surfaces next door.
    for path in (
        "backend-api/settings/account_user_setting",
        "backend-api/accounts/optimized/check",
        "backend-api/codex/notification/subscriptions",
        "backend-api/auth/session",
    ):
        assert policy.PLUS.match(path, "POST") is None, path


def test_selection_is_scoped_to_the_seat_that_owns_the_conversation():
    """Allowing the path is half of it; the seat guard must still run."""
    body = json.dumps({"conversation_id": "6b02923b-6224-83ea-a026-8e779e85b9f3"}).encode()
    resources = policy.resources_in(
        "backend-api/paragen_submission", QueryParams(""), body
    )
    assert "6b02923b-6224-83ea-a026-8e779e85b9f3" in resources


def test_selection_body_without_an_owned_id_yields_no_resources():
    resources = policy.resources_in(
        "backend-api/paragen_submission",
        QueryParams(""),
        json.dumps({"choice": 2}).encode(),
    )
    assert not resources


# ---------------------------------------------------------------- 整条链路上游收到


CONV = "6b02923b-6224-83ea-a026-8e779e85b9f3"


@pytest.fixture
def selection_upstream(two):
    """The submit answers 200 and is recorded, so "reached upstream" is checkable."""
    base, pool, upstream = two
    upstream.pages[PATH] = ("application/json", b'{"ok":true}')
    return base, pool, upstream


async def test_the_selection_reaches_upstream_for_the_seat_that_owns_it(selection_upstream):
    """放行之后真正要看的是这一条：上游**收到了**，而不是我们回了 200。"""
    base, pool, upstream = selection_upstream
    pool.ledger(ACCOUNT).claim(CONV, "seat-1")
    async with _serve_client() as client:
        answer = await client.post(
            f"{base}{PATH}",
            json={"conversation_id": CONV, "choice": 2},
            headers=seat("seat-1"),
        )
    assert answer.status_code == 200, answer.text
    forwarded = [seen for seen in upstream.seen if seen.target.startswith(PATH)]
    assert len(forwarded) == 1, "上游一次都没收到——那就是原来那个 bug"


async def test_another_seats_conversation_still_cannot_be_selected(selection_upstream):
    """路径放行了，归属没有跟着放宽。别人的会话照样 403 且不外发。"""
    base, pool, upstream = selection_upstream
    pool.ledger(ACCOUNT).claim(CONV, "seat-1")
    async with _serve_client() as client:
        answer = await client.post(
            f"{base}{PATH}",
            json={"conversation_id": CONV, "choice": 2},
            headers=seat("seat-2"),
        )
    assert answer.status_code == 403, answer.text
    assert answer.json()["detail"] == "此内容不属于当前席位"
    assert not [seen for seen in upstream.seen if seen.target.startswith(PATH)]
