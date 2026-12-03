"""The account's allowances, divided across the seats.

The two halves have to agree or the split is theatre: what a seat is *told* it
has and what it is *allowed* to do. A test that only checks the arithmetic would
pass on a mirror that never refuses anything, and a test that only checks the
refusal would pass on a mirror that shows every seat the account's number.
"""
from __future__ import annotations

from mirror import quota
from tests.fake_upstream import LIMITS
from tests.conftest import as_seat

# A window that has not ended, and one that has.
FAR = "2099-01-01T00:00:00+00:00"
PAST = "2000-01-01T00:00:00+00:00"


async def test_an_image_generated_inside_a_turn_is_charged_to_that_seat(proxy):
    """`image_gen` can only be charged **after** the turn, from the send's own
    stream — the tool runs inside the turn and upstream decides whether to run it,
    so there is no earlier moment that knows.

    Measured in production, and this is the whole test: `_counting` charged the
    counter's own method on a `Quota`, which has no such method, so the exception
    came out of the streaming generator — **every turn that generated a picture**
    ended with the reply never arriving, and all that reached the passenger was a
    truncated response. Nothing else could see it: the send answers 200, the
    seats are governed correctly, and the only symptom is the missing reply.
    """
    client, base, _, upstream = proxy

    def left(doc):
        return next(r["remaining"] for r in doc.json()["limits_progress"]
                    if r["feature_name"] == "image_gen")

    seat = as_seat("seat-1")
    before = left(await client.post(f"{base}/backend-api/conversation/init",
                                    json={}, headers=seat))
    upstream.image_gen = True
    sent = await client.post(f"{base}/backend-api/f/conversation",
                             json={"messages": []}, headers=seat)
    assert sent.status_code == 200
    after = left(await client.post(f"{base}/backend-api/conversation/init",
                                   json={}, headers=seat))

    assert before == 1, "每个席位应当分到窗口的三分之一"
    assert after == 0, "生成了一张图，而这个席位的额度没有动"


async def test_one_seat_spending_does_not_shrink_anothers_share(proxy):
    """The bug this was reported as, and the reason the total is frozen.

    Upstream reports what is left *on the account*. Deriving the share from that
    live number means every seat's allowance falls whenever any seat spends —
    measured, and it reads as contagion: enter one seat, and the other two cards'
    numbers move with it. Only the seat that spent something should see its own
    number move.
    """
    client, base, _, _ = proxy

    def shares(doc):
        return {r["feature_name"]: r["remaining"]
                for r in doc.json()["limits_progress"]}

    before = shares(await client.post(f"{base}/backend-api/conversation/init",
                                      json={}, headers=as_seat("seat-2")))
    await client.post(f"{base}/backend-api/files", json={}, headers=as_seat("seat-1"))
    after = shares(await client.post(f"{base}/backend-api/conversation/init",
                                     json={}, headers=as_seat("seat-2")))

    assert before["file_upload"] == 1, "每个席位应当分到窗口的三分之一"
    assert after["file_upload"] == 1, "另一个席位花钱，把它这里的额度也吃掉了"


def test_a_window_is_frozen_once_and_its_counters_stay() -> None:
    """The defect this pins, and it was found from outside the code: an
    allowance was pinned by hand and the mirror recomputed it anyway.

    **Upstream's `reset_after` is rolling** — roughly "now plus the window
    length", recomputed on every answer — so using it as the window's identity
    made every observation look like a new window. Two consequences, and the
    second is worse than the first: the share went back to following the live
    account figure, so one seat spending shrank everybody's allowance; and the
    counters were cleared, so a seat could spend its share again every minute.

    So the two looks below carry *different* moments, which is what upstream
    really sends, and nothing may move.
    """
    usage = quota.Usage("")
    usage.observe("f", 3, "2099-01-01T00:00:00+00:00")
    usage.add("f", "seat-1", 1)

    usage.observe("f", 2, "2099-01-01T00:00:07+00:00")   # seven seconds later
    assert usage.total("f") == 3, "滚动的 reset_after 被当成了新窗口，总额被重算"
    assert usage.used("f", "seat-1") == 1, "计数被清掉了"


def test_a_window_that_has_ended_starts_again() -> None:
    """The other half: when the moment the window ends actually passes, both the
    counters and the total start over."""
    usage = quota.Usage("")
    usage.observe("f", 5, "2000-01-01T00:00:00+00:00")    # already over
    usage.add("f", "seat-1", 2)

    usage.observe("f", 5, "2099-01-01T00:00:00+00:00")    # the next look notices
    assert usage.used("f", "seat-1") == 0
    assert usage.total("f") == 5


def test_a_remainder_smaller_than_a_seat_belongs_to_the_owner() -> None:
    """Any other rule promises more than the account has. With `image_gen` at 1,
    rounding up hands three seats an image each out of the one that exists — and
    the last of them is refused by upstream instead of by us, which is a worse
    refusal because it happens after the passenger waited."""
    usage = quota.Usage("")
    q = quota.Quota(None, usage, 3)
    for feature, total in (("f3", 3), ("f11", 11), ("f2", 2), ("f1", 1), ("f0", 0)):
        usage.observe(feature, total, FAR)
    assert q.share("f3") == 1
    assert q.share("f11") == 3
    assert q.share("f2") == 0
    assert q.share("f1") == 0
    assert q.share("f0") == 0
    # A window nobody has seen yet has no share to give.
    assert q.share("unseen") == 0


async def test_one_seat_using_its_share_does_not_spend_anothers(proxy):
    """The point of the whole thing. Three uploads on the account, one seat each:
    the first seat's upload must not leave the second seat with nothing."""
    client, base, _, _ = proxy

    first = await client.post(f"{base}/backend-api/files", json={}, headers=as_seat("seat-1"))
    assert first.status_code == 200

    second = await client.post(f"{base}/backend-api/files", json={}, headers=as_seat("seat-2"))
    assert second.status_code == 200, "席位二被席位一的花费牵连了"


async def test_a_seat_is_refused_once_its_share_is_spent(proxy):
    client, base, _, upstream = proxy

    allowed = await client.post(f"{base}/backend-api/files", json={}, headers=as_seat("seat-1"))
    assert allowed.status_code == 200

    before = len(upstream.seen)
    spent = await client.post(f"{base}/backend-api/files", json={}, headers=as_seat("seat-1"))
    assert spent.status_code == 429
    assert spent.headers.get("x-chatshare-denied") == "1"
    assert len(upstream.seen) == before, "超出份额的请求不该到达上游"


async def test_the_refusal_says_whose_allowance_ran_out(proxy):
    """The boundary walked on the deployed site: all three seats driven to zero
    on all four capped features, then each one asked for the feature.

    What a passenger must be able to tell apart is "my share is spent" from "this
    mirror is broken", so the sentence carries both numbers — the seat's share
    and what the *account* still has. Measured on the real site at zero:

        席位的 file_upload 额度已用完（账号剩 80，本席位分到 26）
        席位的 deep_research 额度已用完（账号剩 23，本席位分到 8）

    The account figure being non-zero is the point: it proves the refusal is this
    mirror's deliberate split rather than upstream running dry.
    """
    client, base, _, _ = proxy
    assert (await client.post(f"{base}/backend-api/files", json={},
                              headers=as_seat("seat-1"))).status_code == 200
    spent = await client.post(f"{base}/backend-api/files", json={},
                              headers=as_seat("seat-1"))
    assert spent.status_code == 429
    detail = spent.json()["detail"]
    assert "file_upload" in detail, "没说是哪个功能"
    assert "额度已用完" in detail, "没说是额度的问题"
    assert "本席位分到" in detail, "没说这是席位份额，读起来会像系统故障"
    assert "账号剩" in detail, "没给账号的余量，分不清是我们切分的还是上游没了"


async def test_a_seat_at_zero_is_refused_before_upstream_hears_of_it(proxy):
    """Refused here, not there. Two reasons it matters at exactly zero: the
    account's own allowance must not be spent by a seat that has none left, and
    upstream's 429 would carry *its* wording, which blames the account."""
    client, base, _, upstream = proxy
    await client.post(f"{base}/backend-api/files", json={}, headers=as_seat("seat-1"))
    before = len(upstream.seen)
    for _ in range(3):
        refused = await client.post(f"{base}/backend-api/files", json={},
                                    headers=as_seat("seat-1"))
        assert refused.status_code == 429
    assert len(upstream.seen) == before, "零额度的请求仍然打到了上游"


async def test_one_seat_at_zero_does_not_silence_another(proxy):
    """Measured on the deployed site as part of the same walk: with every seat
    driven to zero, each was refused on *its own* count, and the owner was still
    allowed (`file_upload` answered 200 for the owner at the same moment the
    three seats got 429).

    Asserted on the ledger rather than only on status codes, because the fixture
    gives each seat a share of one — so "seat-2 is refused" is ambiguous between
    a shared counter and its own share being spent, and a status code cannot tell
    them apart.
    """
    client, base, _, _ = proxy
    assert (await client.post(f"{base}/backend-api/files", json={},
                              headers=as_seat("seat-1"))).status_code == 200
    assert (await client.post(f"{base}/backend-api/files", json={},
                              headers=as_seat("seat-1"))).status_code == 429

    usage = quota.Usage("")
    # Both seats present in the ledger first, then charge only one: a counter
    # that leaks sideways shows up here and not in a one-seat ledger.
    usage.add("file_upload", "seat-1", 1)
    usage.add("file_upload", "seat-2", 1)
    before = usage.used("file_upload", "seat-2")
    usage.add("file_upload", "seat-1", 1)
    assert usage.used("file_upload", "seat-1") == 2
    assert usage.used("file_upload", "seat-2") == before, \
        "一个席位的消费记到了别人头上"
    assert usage.used("file_upload", "seat-3") == 0

    # The owner is never charged, so a seat at zero cannot silence them.
    usage.add("file_upload", "owner", 1)
    assert usage.used("file_upload", "owner") == 0, "号主被记账了，份额会把账号主人也锁住"


async def test_the_owner_is_not_capped(proxy):
    """The allowance is the account's, and the owner is the account."""
    client, base, _, _ = proxy
    for _ in range(4):
        response = await client.post(f"{base}/backend-api/files", json={})
        assert response.status_code == 200


async def test_a_seat_is_told_its_own_allowance_not_the_accounts(proxy):
    """The interface and the wall read the same number. Left disagreeing, the
    page offers a feature the very next request refuses — which reads as a
    broken product rather than as a spent allowance."""
    client, base, _, _ = proxy

    owner = await client.post(f"{base}/backend-api/conversation/init", json={})
    theirs = await client.post(f"{base}/backend-api/conversation/init", json={},
                               headers=as_seat("seat-1"))

    def by_name(doc):
        return {r["feature_name"]: r["remaining"] for r in doc.json()["limits_progress"]}

    assert by_name(owner)["file_upload"] == 3, "号主看的应当还是账号的数"
    assert by_name(theirs)["file_upload"] == 1, "席位应当看到自己那一份"

    # And after spending it, the number it is shown follows.
    await client.post(f"{base}/backend-api/files", json={}, headers=as_seat("seat-1"))
    after = await client.post(f"{base}/backend-api/conversation/init", json={},
                              headers=as_seat("seat-1"))
    assert by_name(after)["file_upload"] == 0


async def test_a_feature_upstream_stops_reporting_is_not_invented(proxy):
    """If upstream drops a feature from its own list, the seat is not refused
    for something nobody is counting any more."""
    client, base, _, _ = proxy
    q = quota.Quota(None, quota.Usage(""), 3)
    assert await q.spend("seat-1", "not_a_feature") is None
    assert await q.spend("seat-1", "reason") is None, "只展示的功能不该被拒绝"


def test_the_page_is_told_what_a_seat_has_run_out_of() -> None:
    """The app does not disable a spent feature and answers the refusal with its
    own generic wording, which points at the account's rate limit instead of at
    this seat's share. So the sentence is supplied, and these are the rules for
    supplying it: only what is actually enforced, and the owner told differently
    because the allowance is the account's.
    """
    spent = {"account": 80, "share": 26, "used": 26, "left": 0,
             "refusable": True, "countable": False}
    ok = {"account": 120, "share": 40, "used": 0, "left": 40,
          "refusable": False, "countable": True}

    notes = quota.spent_notes({"file_upload": spent, "image_gen": ok}, "seat-1")
    assert len(notes) == 1 and "file_upload" in notes[0] and "本席位" in notes[0]

    owner = quota.spent_notes({"file_upload": spent}, "owner")
    assert "账号的" in owner[0], "号主看到的是账号的说法，不是席位的"

    # Reported-but-not-enforced features are never announced: nothing would
    # actually refuse them, so the sentence would be a lie.
    quiet = {"reason": {**spent, "refusable": False, "countable": False}}
    assert quota.spent_notes(quiet, "seat-1") == ()
