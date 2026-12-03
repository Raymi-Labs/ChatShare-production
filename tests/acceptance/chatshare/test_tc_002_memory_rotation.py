"""TC-002/004: settings proof follows verified identity, never a stale token.

Network transport is the existing deterministic policy adapter fixture. Account
rotation, deletion/reimport and policy persistence use the real SQLite store.
This slice cannot establish real ST/RT compatibility or multi-process leases.
"""
import copy
import json
import sqlite3

import pytest

import test_tc_002_memory as memory
from gateway import memory_policy
from utils import fleet_health, store

policy_env = memory.policy_env
TOKEN = memory.TOKEN
ROTATED = "synthetic-rotated-memory-credential"


def durable_policy(token):
    with sqlite3.connect(store._db_path()) as connection:
        row = connection.execute(
            "SELECT payload FROM account_probe_dimensions WHERE token=?", (token,),
        ).fetchone()
    return json.loads(row[0]).get("dimensions", {}).get("memory_policy", {}) if row else {}


def assert_not_ready(token):
    assert durable_policy(token).get("status") != "ok"
    with store._connect() as connection:
        assert not store.account_memory_ready(token, conn=connection)


@pytest.mark.parametrize("protocol", ["legacy", "modern"])
async def test_tc_002_verify_rotation_persists_proof_on_same_current_account(
        policy_env, monkeypatch, make_access_token, protocol):
    original = store.get_account(TOKEN)
    if protocol == "modern":
        policy_env.modern_supported = True
        policy_env.settings = copy.deepcopy(memory.MODERN_OFF)
        policy_env.settings["settings"]["m3m"] = True

    async def rotating_verify(token):
        assert token == TOKEN
        assert store.rename_account(TOKEN, ROTATED)
        return make_access_token(account_id=memory.ACCOUNT_ID, user_id=memory.USER_ID)

    monkeypatch.setattr(fleet_health, "verify_token", rotating_verify)
    result = await fleet_health._maintain_memory_policy(TOKEN)
    current = store.get_account(ROTATED)
    assert current["account_id"] == original["account_id"]
    assert current["credential_version"] > original["credential_version"]
    assert result["status"] == "ok"
    proof = durable_policy(ROTATED)
    assert proof.get("status") == "ok", "successful probe was lost on the obsolete credential key"
    # m3m_opted_out identifies the modern protocol; it is not itself a
    # controllable Memory setting or a required persisted policy field.
    expected_settings = {"sunshine": False, "moonshine": False}
    if protocol == "modern":
        expected_settings.update(m3m=False, hive_referenced_in_internal_knowledge=False)
    assert proof["settings"] == expected_settings
    with store._connect() as connection:
        assert store.account_memory_ready(ROTATED, conn=connection)
    assert store.get_account(TOKEN) is None
    assert durable_policy(TOKEN) == {}


async def test_tc_002_final_false_write_cannot_report_success(policy_env, monkeypatch):
    original_write = store.set_memory_policy
    rejected = []

    def fail_successful_proof(token, policy, checked_at, **kwargs):
        if policy.get("status") == "ok":
            rejected.append(token)
            return False
        return original_write(token, policy, checked_at, **kwargs)

    monkeypatch.setattr(store, "set_memory_policy", fail_successful_proof)
    result = await fleet_health._maintain_memory_policy(TOKEN)
    assert rejected, "fault injection must reach final persistence"
    assert result["status"] != "ok", "a failed durable write is not a prepared account"
    assert_not_ready(TOKEN)


async def test_tc_002_deleted_and_reimported_token_never_inherits_inflight_proof(
        policy_env, monkeypatch, make_access_token):
    original = store.get_account(TOKEN)

    async def reimport_during_verify(token):
        store.delete_account(token)
        store.upsert_account(token, status="healthy", plan_type="plus")
        assert store.get_account(token)["account_id"] != original["account_id"]
        return make_access_token(account_id=memory.ACCOUNT_ID, user_id=memory.USER_ID)

    monkeypatch.setattr(fleet_health, "verify_token", reimport_during_verify)
    result = await fleet_health._maintain_memory_policy(TOKEN)
    assert result["status"] != "ok"
    assert_not_ready(TOKEN)


async def test_tc_004_delayed_proof_cannot_overwrite_new_version_failure(policy_env, monkeypatch):
    original_prepare = memory_policy.prepare_memory_policy
    before = store.get_account(TOKEN)
    newer_failure = {"status": "failed", "reason": "newer_generation_probe_failed"}

    async def rotate_after_readback(*args, **kwargs):
        result = await original_prepare(*args, **kwargs)
        assert result["status"] == "ok"
        assert store.rename_account(TOKEN, ROTATED)
        # Returning to the same token makes token-only checks insufficient.
        assert store.rename_account(ROTATED, TOKEN)
        current = store.get_account(TOKEN)
        assert current["account_id"] == before["account_id"]
        assert current["credential_version"] > before["credential_version"]
        assert store.set_memory_policy(TOKEN, newer_failure, 1_800_000_000)
        return result

    monkeypatch.setattr(memory_policy, "prepare_memory_policy", rotate_after_readback)
    result = await fleet_health._maintain_memory_policy(TOKEN)
    assert result["status"] != "ok"
    assert durable_policy(TOKEN)["reason"] == newer_failure["reason"]
    assert_not_ready(TOKEN)


async def test_tc_002_same_version_preparation_remains_persistent_regression(policy_env):
    before = store.get_account(TOKEN)
    result = await fleet_health._maintain_memory_policy(TOKEN)
    assert result["status"] == "ok"
    assert durable_policy(TOKEN)["settings"] == memory.OFF["settings"]
    assert store.get_account(TOKEN)["account_id"] == before["account_id"]
    assert store.get_account(TOKEN)["credential_version"] == before["credential_version"]
    with store._connect() as connection:
        assert store.account_memory_ready(TOKEN, conn=connection)


async def test_tc_002_missing_account_never_gets_success_or_network_probe_regression(policy_env):
    store.delete_account(TOKEN)
    result = await fleet_health._maintain_memory_policy(TOKEN)
    assert result["status"] != "ok"
    assert policy_env.calls == []
    assert durable_policy(TOKEN) == {}
