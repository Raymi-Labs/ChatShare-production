"""IR-01: observable history-classification backoff and isolation promises.

The upstream is synthetic. These checks do not certify a production account or
network and deliberately exercise the real policy entry point without inspecting
its cache representation.
"""
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from types import SimpleNamespace
from uuid import uuid4
import math
import time

import pytest
from fastapi import HTTPException

from gateway import work_policy as policy


CID = "11111111-2222-4333-8444-555555555555"
OTHER_CID = "99999999-2222-4333-8444-555555555555"


@pytest.fixture
def history(monkeypatch):
    clock = SimpleNamespace(mono=100.0, wall=float(int(time.time())))
    # Replace only the policy's clock; do not freeze asyncio's event-loop clock.
    monkeypatch.setattr(policy, "time", SimpleNamespace(
        monotonic=lambda: clock.mono, time=lambda: clock.wall))
    state = SimpleNamespace(clock=clock, status=429, retry_after="30", origin="chat",
                            calls=[], closes=0)

    class Client:
        def __init__(self, **kwargs):
            pass

        async def get(self, url, **kwargs):
            state.calls.append((url, kwargs))
            assert "/backend-api/conversation/" in url, "no model/generation request before history proof"
            cid = url.rsplit("/", 1)[-1]
            headers = {} if state.retry_after is None else {"Retry-After": state.retry_after}
            return SimpleNamespace(status_code=state.status, headers=headers,
                json=lambda: {"conversation_id": cid, "conversation_origin": state.origin})

        async def close(self):
            state.closes += 1

    state.args = dict(account=f"ir01-{uuid4()}", base_url="https://upstream.invalid",
                      headers={"chatgpt-account-id": "workspace-a"}, cookies={}, fp={},
                      client_type=Client)

    async def check(cid=CID, **overrides):
        return await policy._enforce_existing_conversation(
            {"conversation_id": cid}, **{**state.args, **overrides})

    def advance(seconds):
        clock.mono += seconds
        clock.wall += seconds

    state.check = check
    state.advance = advance
    return state


async def rejected(call):
    with pytest.raises(HTTPException) as exc:
        await call
    return exc.value


def retry_seconds(exc, now):
    headers = {key.lower(): value for key, value in (exc.headers or {}).items()}
    assert "retry-after" in headers, "429 must tell the client when it can retry"
    raw = headers["retry-after"]
    try:
        seconds = float(raw)
    except (ValueError, TypeError):
        seconds = parsedate_to_datetime(raw).timestamp() - now
    assert math.isfinite(seconds), "Retry-After cannot be NaN or infinite"
    return seconds


@pytest.mark.parametrize("header_kind", ["seconds", "http-date"])
async def test_history_429_preserves_rate_limit_and_valid_retry_after(history, header_kind):
    if header_kind == "http-date":
        history.retry_after = format_datetime(datetime.fromtimestamp(
            history.clock.wall + 30, timezone.utc), usegmt=True)
    exc = await rejected(history.check())
    assert exc.status_code == 429
    assert retry_seconds(exc, history.clock.wall) == pytest.approx(30, abs=1)
    assert len(history.calls) == history.closes == 1


async def test_repeated_history_checks_do_not_hit_upstream_during_backoff(history):
    await rejected(history.check())
    history.advance(7)
    again = await rejected(history.check())
    history.advance(8)
    later = await rejected(history.check())
    assert len(history.calls) == history.closes == 1, "one 429 must stop repeated history GETs"
    assert again.status_code == later.status_code == 429
    assert retry_seconds(again, history.clock.wall - 8) == pytest.approx(23, abs=1)
    assert retry_seconds(later, history.clock.wall) == pytest.approx(15, abs=1)


async def test_backoff_expires_and_successful_history_read_can_resume(history):
    await rejected(history.check())
    history.status = 200
    history.advance(29)
    before_expiry = await rejected(history.check())
    assert before_expiry.status_code == 429
    assert len(history.calls) == 1
    history.advance(2)
    await history.check()
    assert len(history.calls) == history.closes == 2
    await history.check()
    assert len(history.calls) == 2, "successful classification should retain normal proof reuse"


@pytest.mark.parametrize("scope", ["account", "workspace", "upstream", "conversation"])
async def test_backoff_does_not_leak_to_another_history_scope(history, scope):
    first = await rejected(history.check())
    history.status = 200
    changed = {
        "account": {"account": f"ir01-other-{uuid4()}"},
        "workspace": {"headers": {"ChatGPT-Account-ID": "workspace-b"}},
        "upstream": {"base_url": "https://other-upstream.invalid"},
        "conversation": {"cid": OTHER_CID},
    }[scope]
    await history.check(**changed)
    assert len(history.calls) == 2, "another scope must get its own upstream proof"
    original = await rejected(history.check())
    assert first.status_code == original.status_code == 429
    assert len(history.calls) == history.closes == 2, "other scope success cannot clear original backoff"


async def test_after_rate_limit_work_history_still_cannot_generate(history):
    await rejected(history.check())
    history.advance(31)
    history.status = 200
    history.origin = "tpp"
    for _ in range(2):
        exc = await rejected(policy.enforce_work_policy(
            {"model": "example-chat", "conversation_id": CID}, **history.args))
        assert exc.status_code == 403
        assert "Work" in str(exc.detail)
    assert len(history.calls) == history.closes == 3, "denied Work cannot acquire a successful Chat proof"


async def test_history_backoff_does_not_bypass_foreign_owner_rejection(history, monkeypatch):
    await rejected(history.check())
    monkeypatch.setattr(policy, "conversation_is_foreign", lambda cid, seed: True)
    with pytest.raises(HTTPException) as exc:
        policy.enforce_conversation_owner({"conversation_id": CID}, "another-user")
    assert exc.value.status_code == 404
    assert len(history.calls) == 1


@pytest.mark.parametrize("raw", [None, "nonsense", "NaN", "Infinity", "-8", "0", "1e309", "9" * 400],
                         ids=["missing", "malformed", "nan", "infinite", "negative", "zero", "overflow", "overflow-digits"])
async def test_unusable_retry_after_is_finite_bounded_and_recovers(history, raw):
    history.retry_after = raw
    exc = await rejected(history.check())
    assert exc.status_code == 429
    delay = retry_seconds(exc, history.clock.wall)
    assert 0 < delay <= 3600, "invalid or enormous hints need a finite, bounded retry budget"
    history.advance(min(0.1, delay / 2))
    await rejected(history.check())
    assert len(history.calls) == 1
    history.status = 200
    history.advance(delay + 1)
    await history.check()
    assert len(history.calls) == history.closes == 2


async def test_long_valid_retry_after_is_not_shortened(history):
    history.retry_after = "86400"
    exc = await rejected(history.check())
    assert exc.status_code == 429
    assert retry_seconds(exc, history.clock.wall) >= 86400
    history.advance(3601)
    during_wait = await rejected(history.check())
    assert during_wait.status_code == 429
    assert retry_seconds(during_wait, history.clock.wall) >= 86400 - 3601
    assert len(history.calls) == history.closes == 1
    history.status = 200
    history.advance(86400)
    await history.check()
    assert len(history.calls) == history.closes == 2
