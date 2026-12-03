"""TC-007: persistent, single-use exchange and per-entitlement authorization.

The server-only host map selects a tier; it cannot grant an entitlement. This
core increment does not prove HTTP cookie flags, CSRF/Origin, WS revocation
timing, connector isolation or real HTTPS browser behavior.
"""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

from utils import configs, entitlement_store, seat_store, store

NOW = 1_800_000_000
EMAIL = "session-owner@example.test"
SID = "synthetic-website-device-one"
HOSTS = {"plus": "plus.chatshare.test", "pro": "pro.chatshare.test"}
NONCE = "synthetic-target-browser-flow-nonce-000001"
ROOT = Path(__file__).resolve().parents[3]


def core():
    assert importlib.util.find_spec("utils.chat_sessions") is not None, (
        "Missing persistent per-entitlement chat exchange/session core"
    )
    module = importlib.import_module("utils.chat_sessions")
    for operation in ("issue_exchange", "consume_exchange", "authorize_session"):
        assert callable(getattr(module, operation, None)), f"Missing {operation}"
    return module


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(configs, "chat_hosts", dict(HOSTS), raising=False)
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 3)
    store.create_user_with_trial(EMAIL, password_hash="synthetic", seed="session-owner-seed",
                                 status="active", trial_tier="plus", trial_total=3)
    assert store.create_user_session(SID, EMAIL, now=NOW, expires_at=NOW + 3600)


def delivered(tier="plus", *, expires=NOW + 1800):
    token = "synthetic-upstream-credential-" + tier
    store.upsert_account(token, status="healthy", plan_type=tier)
    prepared_memory_off(token, now=NOW)
    oid = "paid-" + tier
    store.create_order(oid, EMAIL, tier + "-shared-1m", "100")
    assert store.activate_order(oid, expires)
    rows = entitlement_store.sync_user_entitlements(EMAIL, now=NOW)["entitlements"]
    entitlement = next(row for row in rows if row["tier"] == tier)
    result = entitlement_store.activate_entitlement(EMAIL, entitlement["entitlement_id"], now=NOW)
    assert result["status"] == "active"
    return result


def issue(entitlement, *, sid=SID, nonce=NONCE, now=NOW):
    return core().issue_exchange(sid, entitlement["entitlement_id"],
                                 HOSTS[entitlement["tier"]], nonce, now=now)


def session(entitlement, *, sid=SID):
    code = issue(entitlement, sid=sid)
    assert isinstance(code, str) and len(code) >= 32
    secret = core().consume_exchange(code, HOSTS[entitlement["tier"]], NONCE, now=NOW)
    assert isinstance(secret, str) and len(secret) >= 32
    assert secret != code
    return secret


def authorized(secret, tier="plus", *, now=NOW):
    return core().authorize_session(secret, HOSTS[tier], now=now)


def seat(entitlement):
    with store._connect() as connection:
        return seat_store.get(connection, entitlement["entitlement_id"])


def test_tc_007_two_tiers_keep_independent_stable_context_without_credentials():
    plus, pro = delivered(), delivered("pro")
    secrets = [session(plus), session(pro)]
    assert secrets[0] != secrets[1]
    for secret, entitlement in zip(secrets, (plus, pro)):
        context = authorized(secret, entitlement["tier"])
        assert context["entitlement_id"] == entitlement["entitlement_id"]
        assert context["account_id"] == entitlement["account_id"]
        assert context["generation"] == seat(entitlement).generation
        encoded = json.dumps(context)
        assert EMAIL not in encoded
        assert "synthetic-upstream-credential" not in encoded
        assert "session-owner-seed" not in encoded
        assert not {"access_token", "session_token", "refresh_token", "token"} & context.keys()


@pytest.mark.parametrize("elapsed,accepted", [(59, True), (60, False)])
def test_tc_007_exchange_has_exact_sixty_second_deadline(elapsed, accepted):
    entitlement = delivered()
    code = issue(entitlement)
    assert code
    result = core().consume_exchange(code, HOSTS["plus"], NONCE, now=NOW + elapsed)
    assert bool(result) is accepted


def test_tc_007_exchange_is_consumed_once_and_entering_does_not_charge_trial():
    entitlement = delivered()
    before = store.get_trial_grant(EMAIL)
    code = issue(entitlement)
    assert core().consume_exchange(code, HOSTS["plus"], NONCE, now=NOW)
    assert core().consume_exchange(code, HOSTS["plus"], NONCE, now=NOW) is None
    assert store.get_trial_grant(EMAIL) == before
    assert store.count_open_trial_reservations(EMAIL) == 0


@pytest.mark.parametrize("host,nonce", [
    (HOSTS["pro"], NONCE),
    (HOSTS["plus"] + ".attacker.test", NONCE),
    (HOSTS["plus"], "another-browser-nonce"),
    (HOSTS["plus"], ""),
])
def test_tc_007_exchange_rejects_wrong_host_or_browser_nonce(host, nonce):
    code = issue(delivered())
    assert code
    assert core().consume_exchange(code, host, nonce, now=NOW) is None


@pytest.mark.parametrize("invalid", ["no_sid", "unknown_sid", "other_owner", "wrong_tier", "host_suffix"])
def test_tc_007_issue_requires_registered_own_sid_and_server_host(invalid):
    entitlement = delivered()
    sid, host = SID, HOSTS["plus"]
    if invalid == "no_sid":
        sid = ""
    elif invalid == "unknown_sid":
        sid = "unregistered-legacy-session"
    elif invalid == "other_owner":
        store.create_user_with_trial("other@example.test", password_hash="synthetic", seed="other-seed",
                                     status="active", trial_tier="plus", trial_total=3)
        sid = "other-device"
        assert store.create_user_session(sid, "other@example.test", now=NOW, expires_at=NOW + 3600)
    elif invalid == "wrong_tier":
        host = HOSTS["pro"]
    else:
        host += ".attacker.test"
    assert core().issue_exchange(sid, entitlement["entitlement_id"], host, NONCE, now=NOW) is None


def test_tc_007_revoked_sid_cannot_consume_previously_issued_code():
    code = issue(delivered())
    assert code
    assert store.revoke_user_session(SID, email=EMAIL, now=NOW)
    assert core().consume_exchange(code, HOSTS["plus"], NONCE, now=NOW) is None


def test_tc_007_authorization_version_change_invalidates_unconsumed_code():
    code = issue(delivered())
    assert code
    # Isolate authorization-version checking from the separate sid-revoke gate.
    with store._connect() as connection:
        connection.execute("UPDATE user_auth SET pw_version=pw_version+1 WHERE email=?", (EMAIL,))
    assert core().consume_exchange(code, HOSTS["plus"], NONCE, now=NOW) is None


def test_tc_007_device_logout_revokes_both_tiers_but_not_another_device():
    plus, pro = delivered(), delivered("pro")
    first_plus, first_pro = session(plus), session(pro)
    assert store.create_user_session("second-device", EMAIL, now=NOW, expires_at=NOW + 3600)
    second = session(plus, sid="second-device")
    assert store.revoke_user_session(SID, email=EMAIL, now=NOW)
    assert authorized(first_plus) is None
    assert authorized(first_pro, "pro") is None
    assert authorized(second)["account_id"] == plus["account_id"]


def test_tc_007_password_version_change_revokes_established_chat_session():
    secret = session(delivered())
    with store._connect() as connection:
        connection.execute("UPDATE user_auth SET pw_version=pw_version+1 WHERE email=?", (EMAIL,))
    assert authorized(secret) is None


def test_tc_007_frozen_user_cannot_continue_established_chat_session():
    secret = session(delivered())
    store.upsert_user_auth(EMAIL, status="disabled")
    assert authorized(secret) is None


def test_tc_007_one_expired_entitlement_does_not_revoke_other_tier():
    plus, pro = delivered(expires=NOW + 30), delivered("pro")
    first, second = session(plus), session(pro)
    assert authorized(first, now=NOW + 29)
    assert authorized(first, now=NOW + 30) is None
    assert authorized(second, "pro", now=NOW + 30)["account_id"] == pro["account_id"]


def test_tc_007_binding_generation_change_revokes_old_context_even_on_same_account():
    entitlement = delivered()
    secret = session(entitlement)
    old_seat = seat(entitlement)
    with store._WRITE_LOCK, store._connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        rebound = seat_store.bind(connection, old_seat.entitlement_id, old_seat.account_id,
                                  old_seat.source_order_id, old_seat.density)
    assert rebound.generation > old_seat.generation
    assert authorized(secret) is None
    fresh = session(entitlement)
    assert authorized(fresh)["generation"] == rebound.generation


def test_tc_007_credential_rotation_keeps_same_session_account_and_generation():
    entitlement = delivered()
    secret = session(entitlement)
    before = authorized(secret)
    assert store.rename_account("synthetic-upstream-credential-plus", "rotated-upstream-credential")
    prepared_memory_off("rotated-upstream-credential", now=NOW)
    after = authorized(secret)
    assert after["account_id"] == before["account_id"]
    assert after["generation"] == before["generation"]
    assert after["entitlement_id"] == before["entitlement_id"]


def test_tc_007_exchange_and_chat_secrets_are_not_persisted_in_plaintext():
    entitlement = delivered()
    code = issue(entitlement)
    assert isinstance(code, str) and len(code) >= 32
    with sqlite3.connect(store._db_path()) as connection:
        before = "\n".join(connection.iterdump())
    assert code not in before
    secret = core().consume_exchange(code, HOSTS["plus"], NONCE, now=NOW)
    assert isinstance(secret, str) and len(secret) >= 32
    with sqlite3.connect(store._db_path()) as connection:
        after = "\n".join(connection.iterdump())
    assert code not in after
    assert secret not in after
    assert authorized(secret)["account_id"] == entitlement["account_id"]


def test_tc_007_session_rejects_a_different_host():
    secret = session(delivered())
    assert core().authorize_session(secret, HOSTS["pro"], now=NOW) is None
    assert core().authorize_session(secret, HOSTS["plus"] + ":8443", now=NOW) is None
    assert authorized(secret)


def test_tc_007_device_expiry_is_checked_after_chat_session_creation():
    secret = session(delivered())
    with store._connect() as connection:
        connection.execute("UPDATE user_sessions SET expires_at=? WHERE sid=?", (NOW + 1, SID))
    assert authorized(secret, now=NOW + 1) is None


def test_tc_007_parallel_processes_can_consume_exchange_only_once(tmp_path):
    entitlement = delivered()
    code = issue(entitlement)
    assert code
    script = """
import json, sys
from pathlib import Path
from utils import configs, chat_sessions
configs.chat_hosts = json.loads(sys.argv[5])
Path(sys.argv[4]).touch()
sys.stdin.readline()
value = chat_sessions.consume_exchange(sys.argv[1], sys.argv[2], sys.argv[3], now=1800000000)
print(json.dumps(value), flush=True)
"""
    environment = {**os.environ, "FLEET_DB_PATH": store._db_path(),
                   "PYTHONPATH": str(ROOT), "PYTHON_DOTENV_DISABLED": "1"}
    processes = []
    markers = [tmp_path / f"ready-{number}" for number in range(4)]
    try:
        for marker in markers:
            processes.append(subprocess.Popen(
                [sys.executable, "-c", script, code, HOSTS["plus"], NONCE, str(marker), json.dumps(HOSTS)],
                env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            ))
        deadline = time.monotonic() + 20
        while not all(marker.exists() for marker in markers):
            assert time.monotonic() < deadline, "Exchange contender startup timed out"
            assert all(process.poll() is None for process in processes), "Exchange contender startup failed"
            time.sleep(0.01)
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()
        results = []
        for process in processes:
            out, error = process.communicate(timeout=20)
            assert process.returncode == 0, error
            results.append(json.loads(out.strip().splitlines()[-1]))
        winners = [result for result in results if result is not None]
        assert len(winners) == 1
        assert authorized(winners[0])["account_id"] == entitlement["account_id"]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
