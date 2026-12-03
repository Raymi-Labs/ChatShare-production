"""Per-account Chrome-process routing: phase-3 pool behaviour.

Two accounts always get different Chrome ports because they build independent
Workers via independent Account records; the connection details live inside
Gate.settings.proxy, which is per-account.

A warming account makes the pool spin-wait until the control plane reports the
process ready (chrome_state == ""), then builds the Worker normally.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from mirror.accounts import Account, AccountSourceUnavailable, StaticAccounts
from mirror.config import Settings
from mirror.pool import Pool, WARMING_TIMEOUT


def _base_settings() -> Settings:
    return Settings(
        upstream_origin="http://127.0.0.1:1",
        proxy=None,
        cookies={},
        user_agent="test/1",
        originator="chatgpt.com",
    )


def _account(account_id: str, proxy: str = "", chrome_state: str = "") -> Account:
    return Account(
        account_id=account_id,
        plan="free",
        proxy=proxy or None,
        chrome_state=chrome_state,
    )


async def test_two_accounts_get_different_chrome_ports() -> None:
    """Workers for distinct accounts carry the account's own proxy; the pool
    never merges them onto a shared connection."""
    acc_a = _account("acc-a", proxy="socks5h://127.0.0.1:19001")
    acc_b = _account("acc-b", proxy="socks5h://127.0.0.1:19002")
    pool = Pool(_base_settings(), StaticAccounts([acc_a, acc_b]))

    worker_a = await pool.worker("acc-a")
    worker_b = await pool.worker("acc-b")

    assert worker_a is not None
    assert worker_b is not None
    assert worker_a.settings.proxy != worker_b.settings.proxy, (
        "two accounts share the same Chrome proxy — expected distinct ports")
    assert worker_a.settings.proxy == "socks5h://127.0.0.1:19001"
    assert worker_b.settings.proxy == "socks5h://127.0.0.1:19002"

    await pool.aclose()


async def test_warming_account_waits_then_connects(monkeypatch) -> None:
    """pool.worker() blocks while chrome_state is 'warming', then returns a
    Worker once the control plane reports the process ready."""
    call_count = 0

    class _WarmingAccounts(StaticAccounts):
        async def get(self, account_id: str) -> Account | None:
            nonlocal call_count
            call_count += 1
            # First two polls: still warming. Third: ready.
            state = "warming" if call_count < 3 else ""
            return replace(_account(account_id, proxy="socks5h://127.0.0.1:19003"),
                           chrome_state=state)

    monkeypatch.setattr("mirror.pool.WARMING_POLL_SECONDS", 0.01)

    pool = Pool(_base_settings(), _WarmingAccounts([_account("acc-w")]))
    worker = await pool.worker("acc-w")

    assert worker is not None
    assert call_count >= 3, "pool should have polled at least until ready"
    await pool.aclose()


async def test_queue_state_raises_503() -> None:
    """chrome_state='queue' means no slot is available; pool.worker() must
    raise AccountSourceUnavailable so the app layer returns 503."""
    pool = Pool(_base_settings(),
                StaticAccounts([_account("acc-q", chrome_state="queue")]))

    with pytest.raises(AccountSourceUnavailable, match="chrome_queue"):
        await pool.worker("acc-q")

    await pool.aclose()
