"""TC002/004: restarting must not postpone Memory recovery by ten minutes.

Real startup registration, paused APScheduler and SQLite evidence. Only upstream
settings transport is synthetic. No timer sleeps, live credentials or warm-up.
"""
import asyncio
import inspect
import json
import time

import pytest

import test_tc_002_memory as memory
from test_tc_002_memory_cycle import scheduled_policy_jobs
from chatgpt import authorization
from gateway.memory_policy import MEMORY_PROOF_SECONDS
from utils import fleet_health, globals, store

policy_env = memory.policy_env
SECOND = "synthetic-memory-startup-pro"
TOKENS = (memory.TOKEN, SECOND)


@pytest.fixture(autouse=True)
def startup_inventory(policy_env, request, monkeypatch):
    """Persist inventory before the explicitly requested startup fixture runs."""
    now = int(time.time())
    state = getattr(request, "param", "pending")
    store.upsert_account(SECOND, status="healthy", plan_type="pro", token_type="access_token")
    monkeypatch.setattr(globals, "token_list", list(TOKENS))
    stamp = now - (MEMORY_PROOF_SECONDS + 1 if state == "stale" else 120)
    for token in TOKENS:
        if state != "missing":
            policy = ({"status": "refresh_pending", "reason": "verification_pending"}
                      if state == "pending" else
                      {"status": "ok", "reason": "ok", "settings": memory.OFF["settings"]})
            assert store.set_memory_policy(token, policy, stamp)
    fleet_health.reset_recovery_state()
    return {"state": state, "stamp": stamp, "before_start": time.time()}



@pytest.mark.parametrize("startup_inventory", ["pending", "stale", "missing", "valid"], indirect=True)
async def test_startup_does_not_require_or_refresh_shared_settings(
        startup_inventory, policy_env, scheduled_policy_jobs):
    assert not any(job.func.__name__ == "check_memory_policies" for job in scheduled_policy_jobs)
    assert not policy_env.calls
    assert authorization._pick_healthy_account(plan_types=["plus"]) == memory.TOKEN
    assert authorization._pick_healthy_account(plan_types=["pro"]) == SECOND
    assert all(store.get_account(token)["status"] == "healthy" for token in TOKENS)
    assert globals.seed_map["existing-user"]["token"] == memory.TOKEN
