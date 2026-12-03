"""TC-002: the actual startup schedule maintains healthy account memory policy.

Use a fresh paused APScheduler and execute its registered fleet callbacks. A
missing memory job is observed as uncorrected drift, not as a missing symbol.
Unrelated startup cleanup, prewarming, refresh and payment work are stubbed or
not invoked. The sibling fixture supplies only fake Clients and a temporary DB.
No real credentials, browser session, socket or production database is used.
"""
import copy
import inspect
import json
import time

import pytest

import test_tc_002_memory as memory
from chatgpt import authorization
from utils import configs, fleet_health, globals, store

# Import only the fixture, not the sibling module's test functions.
policy_env = memory.policy_env


@pytest.fixture
async def scheduled_policy_jobs(policy_env, monkeypatch):
    import app  # noqa: F401 -- initialize route registration before api import
    import api.chat2api as chat_api
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from gateway import admin_config, admin_pool, user
    from utils import acceptance_fixtures, seed_lifecycle, trials

    fresh = AsyncIOScheduler()
    real_start = fresh.start

    async def noop(*args, **kwargs):
        return None

    # Pause timers so only explicitly invoked callbacks run, with no races.
    monkeypatch.setattr(fresh, "start", lambda: real_start(paused=True))
    monkeypatch.setattr(chat_api, "scheduler", fresh)
    monkeypatch.setattr(chat_api, "initialize_from_env", lambda: None)
    monkeypatch.setattr(chat_api, "enable_session_sticky", False)
    monkeypatch.setattr(chat_api, "scheduled_refresh", False)
    monkeypatch.setattr(configs, "enable_antiban", False)
    monkeypatch.setattr(admin_config, "load_persisted_config", lambda: None)
    monkeypatch.setattr(trials, "recover_orphan_reservations", lambda: None)
    monkeypatch.setattr(seed_lifecycle, "freeze_expired_seeds", lambda: None)
    monkeypatch.setattr(user, "purge_deleted_accounts", lambda: None)
    monkeypatch.setattr(admin_pool, "purge_expired_trash", lambda: None)
    monkeypatch.setattr(chat_api.antiban, "init", noop)
    monkeypatch.setattr(acceptance_fixtures, "enabled", lambda: False)
    monkeypatch.setattr(acceptance_fixtures, "spec_path", lambda: "")
    try:
        await chat_api.app_start()
        # Include the existing abnormal-health job: on the RED baseline it
        # genuinely runs, but never inspects this healthy account's settings.
        yield [job for job in fresh.get_jobs()
               if getattr(job.func, "__module__", "") == fleet_health.__name__]
    finally:
        if fresh.running:
            fresh.shutdown(wait=False)



@pytest.mark.parametrize("state", ["missing", "failed", "unknown"])
async def test_health_schedule_does_not_check_shared_settings(policy_env, scheduled_policy_jobs, state):
    if state != "missing":
        store.set_memory_policy(memory.TOKEN, {"status": state, "reason": "settings_unavailable"}, int(time.time()))
    assert not any(job.func.__name__ == "check_memory_policies" for job in scheduled_policy_jobs)
    assert any(job.func.__name__ == "check_abnormal_accounts" for job in scheduled_policy_jobs)
    for job in scheduled_policy_jobs:
        result = job.func(*job.args, **job.kwargs)
        if inspect.isawaitable(result):
            await result
    assert not policy_env.memory_calls()
    assert authorization._pick_healthy_account(plan_types=["plus"]) == memory.TOKEN
