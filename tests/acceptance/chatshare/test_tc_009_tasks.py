"""TC-008/009/010: persistent attempt core, real SQLite and process boundaries.

The internal utils.experience_tasks API below consumes an EXISTING reservation;
there is no new quota ledger. TaskSnapshot is an attribute-bearing typed record.
finish_delivery is an internal trusted transport callback, never a public API
that accepts a browser's self-reported success. get_task.result_body is the
minimal internal text-recovery seam, NOT proof of a user-visible reread feature.

These tests prove the durable core only. Gateway classification, real upstream
reconciliation, scheduler wiring and exclusive pool admission remain separate
integration obligations. All data is synthetic; no upstream or deletion calls.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import selectors
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from utils import store, trials

NOW = 1_800_000_000
MINUTE = 60
HOUR = 3600
DAY = 86400
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def isolated(db):
    pass


def api():
    assert importlib.util.find_spec("utils.experience_tasks") is not None, (
        "Missing persistent ExperienceTask core: transient TrialAttempt cannot "
        "retain and recover an asynchronous research reservation"
    )
    module = importlib.import_module("utils.experience_tasks")
    for name in ("attach_attempt", "get_task", "acquire_lease", "record_submission",
                 "observe", "finish_delivery", "reconcile", "fail"):
        assert callable(getattr(module, name, None)), f"Missing ExperienceTask.{name}"
    return module


def customer(name="alice"):
    email, seed = name + "@example.test", name + "-seed"
    store.create_user_with_trial(email, password_hash="synthetic", seed=seed,
                                 status="active", trial_tier="plus", trial_total=3)
    return email, seed


def attach(*, kind="research", spent=0, name="alice"):
    module = api()
    email, seed = customer(name)
    token = name + "-credential"
    store.upsert_account(token, plan_type="plus", status="healthy")
    aid = store.get_account(token)["account_id"]
    store.upsert_user(seed, current_account=token, plan_type="plus", status="trial")
    for _ in range(spent):
        assert trials.settle(trials.reserve(seed), seed)
    rid = trials.reserve(seed)
    attempt = name + "-attempt"
    module.attach_attempt(attempt, email=email, seed=seed, account_id=aid,
                          reservation_id=rid, kind=kind, now=NOW)
    lease = module.acquire_lease(attempt, owner="scheduler-a", now=NOW, ttl=10 * DAY)
    assert lease is not None
    return SimpleNamespace(m=module, email=email, seed=seed, token=token,
                           aid=aid, rid=rid, attempt=attempt, lease=lease)


def snapshot(t):
    result = t.m.get_task(t.attempt)
    assert result is not None
    return result


def observe(t, status, *, now=NOW, **kwargs):
    return t.m.observe(t.attempt, t.lease, status=status, now=now, **kwargs)


def submit(t):
    assert t.m.record_submission(t.attempt, t.lease, now=NOW)
    observe(t, "running", conversation_id="conversation-original",
            upstream_task_id="research-original")


def complete(t, *, now=NOW + MINUTE, saved=True):
    observe(t, "completed", now=now,
            result_body="Complete research report" if saved else None)


def balance(t, *, used, reserved):
    state = trials.trial_state(t.email, strict=True)
    assert (state["used"], state["reserved"], state["remaining"]) == (
        used, reserved, 3 - used - reserved)


def reconcile(t, now):
    return t.m.reconcile(t.attempt, t.lease, now=now)


def child_env():
    return {**os.environ, "FLEET_DB_PATH": store._db_path(),
            "PYTHONPATH": str(ROOT), "PYTHON_DOTENV_DISABLED": "1"}


def child(code, *args):
    proc = subprocess.run([sys.executable, "-c", code, *map(str, args)],
                          env=child_env(), text=True, capture_output=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_tc_009_attach_uses_original_reservation_without_new_ledger():
    t = attach()
    s = snapshot(t)
    assert (s.attempt_id, s.email, s.account_id, s.reservation_id) == (
        t.attempt, t.email, t.aid, t.rid)
    assert s.settlement == "reserved" and s.submission_count == 0
    balance(t, used=0, reserved=1)
    with store._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM trial_reservations").fetchone()[0] == 1


def test_tc_009_same_attempt_attachment_is_idempotent():
    t = attach()
    submit(t)
    t.m.attach_attempt(t.attempt, email=t.email, seed=t.seed, account_id=t.aid,
                       reservation_id=t.rid, kind="research", now=NOW + 100)
    assert snapshot(t).submission_count == 1
    assert snapshot(t).upstream_task_id == "research-original"
    balance(t, used=0, reserved=1)


def test_tc_009_rejects_foreign_reservation_owner():
    t = attach()
    email, seed = customer("mallory")
    store.upsert_user(seed, current_account=t.token, plan_type="plus", status="trial")
    with pytest.raises(ValueError):
        t.m.attach_attempt("forged", email=email, seed=seed, account_id=t.aid,
                           reservation_id=t.rid, kind="research", now=NOW)
    assert t.m.get_task("forged") is None
    balance(t, used=0, reserved=1)


def test_tc_009_rejects_account_not_bound_to_original_user():
    t = attach()
    store.upsert_account("other-credential", plan_type="plus", status="healthy")
    other = store.get_account("other-credential")["account_id"]
    rid = trials.reserve(t.seed)
    with pytest.raises(ValueError):
        t.m.attach_attempt("wrong-account", email=t.email, seed=t.seed, account_id=other,
                           reservation_id=rid, kind="research", now=NOW)
    assert t.m.get_task("wrong-account") is None


def test_tc_009_one_reservation_cannot_back_two_attempts():
    t = attach()
    with pytest.raises(ValueError):
        t.m.attach_attempt("duplicate", email=t.email, seed=t.seed, account_id=t.aid,
                           reservation_id=t.rid, kind="research", now=NOW)
    balance(t, used=0, reserved=1)


def test_tc_009_account_identity_survives_credential_rotation():
    t = attach()
    submit(t)
    assert store.rename_account(t.token, "rotated-credential")
    assert snapshot(t).account_id == t.aid
    complete(t)
    assert t.m.finish_delivery(t.attempt, complete=True, now=NOW + 61)
    balance(t, used=1, reserved=0)


def test_tc_008_third_attempt_finishes_at_zero_new_admission_balance():
    t = attach(spent=2)
    submit(t)
    balance(t, used=2, reserved=1)
    with pytest.raises(trials.TrialDenied):
        trials.reserve(t.seed)
    complete(t)
    assert t.m.finish_delivery(t.attempt, complete=True, now=NOW + 61)
    balance(t, used=3, reserved=0)


def test_tc_009_dead_process_recovery_preserves_task_and_original_reservation():
    module = api()
    email, seed = customer()
    store.upsert_account("account", plan_type="plus", status="healthy")
    aid = store.get_account("account")["account_id"]
    store.upsert_user(seed, current_account="account", plan_type="plus", status="trial")
    result = child('''
import json, sys
from utils import store, trials, experience_tasks as m
store.init_db()
email, seed, aid, now = sys.argv[1:]
now = int(now)
rid = trials.reserve(seed)
m.attach_attempt("restart", email=email, seed=seed, account_id=aid,
                 reservation_id=rid, kind="research", now=now)
lease = m.acquire_lease("restart", owner="dead-child", now=now, ttl=10)
assert m.record_submission("restart", lease, now=now)
m.observe("restart", lease, status="running", now=now,
          conversation_id="conv-persisted", upstream_task_id="job-persisted")
print(json.dumps({"rid": rid}))
''', email, seed, aid, NOW)
    # The actual process exited; this invokes production PID-based orphan cleanup.
    trials.recover_orphan_reservations()
    assert store.get_trial_reservation(result["rid"])["status"] == "reserved"
    s = module.get_task("restart")
    assert (s.conversation_id, s.upstream_task_id, s.submission_count) == (
        "conv-persisted", "job-persisted", 1)
    recovered = child('''
import json, sys
from utils import experience_tasks as m
now = int(sys.argv[1])
s = m.get_task("restart")
lease = m.acquire_lease("restart", owner="replacement", now=now, ttl=60)
print(json.dumps({"count": s.submission_count, "job": s.upstream_task_id,
                  "resubmitted": m.record_submission("restart", lease, now=now)}))
''', NOW + 11)
    assert recovered == {"count": 1, "job": "job-persisted", "resubmitted": False}


def test_tc_009_two_processes_compete_for_one_database_lease():
    t = attach()
    code = '''
import json, sys
from utils import experience_tasks as m
print("READY", flush=True)
sys.stdin.readline()
lease = m.acquire_lease(sys.argv[1], owner=sys.argv[2], now=int(sys.argv[3]), ttl=60)
print(json.dumps({"won": lease is not None}), flush=True)
'''
    workers = [subprocess.Popen([sys.executable, "-c", code, t.attempt, owner,
                                 str(NOW + 10 * DAY)], env=child_env(),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
               for owner in ("process-a", "process-b")]
    try:
        # Barrier: both interpreters are ready before either starts acquisition.
        for proc in workers:
            with selectors.DefaultSelector() as ready:
                ready.register(proc.stdout, selectors.EVENT_READ)
                assert ready.select(timeout=15), "child lease contender did not start"
            assert proc.stdout.readline().strip() == "READY"
        for proc in workers:
            proc.stdin.write("go\n")
            proc.stdin.flush()
        winners = []
        for proc in workers:
            output, error = proc.communicate(timeout=20)
            assert proc.returncode == 0, error
            winners.append(json.loads(output.strip().splitlines()[-1])["won"])
        assert sorted(winners) == [False, True]
    finally:
        for proc in workers:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_tc_009_expired_lease_takeover_fences_stale_writes():
    t = attach()
    assert t.m.acquire_lease(t.attempt, owner="other", now=NOW + 1, ttl=60) is None
    replacement = t.m.acquire_lease(t.attempt, owner="other", now=NOW + 10 * DAY, ttl=60)
    assert replacement is not None and replacement != t.lease
    assert not observe(t, "running", now=NOW + 10 * DAY, upstream_task_id="stale")
    assert snapshot(t).upstream_task_id is None
    assert t.m.observe(t.attempt, replacement, status="running", now=NOW + 10 * DAY,
                       upstream_task_id="current")
    assert snapshot(t).upstream_task_id == "current"


def test_tc_009_unknown_submit_is_never_blindly_resubmitted():
    t = attach()
    assert t.m.record_submission(t.attempt, t.lease, now=NOW)
    observe(t, "unknown", now=NOW + 1)
    for stamp in (NOW + 2, NOW + 60, NOW + HOUR):
        reconcile(t, stamp)
        assert not t.m.record_submission(t.attempt, t.lease, now=stamp)
    assert snapshot(t).submission_count == 1


def test_tc_008_running_progress_is_not_a_successful_delivery():
    t = attach()
    submit(t)
    assert not t.m.finish_delivery(t.attempt, complete=True, now=NOW + 10)
    balance(t, used=0, reserved=1)
    assert store.query_usage_count(seed=t.seed) == 0


def test_tc_008_upstream_completion_alone_does_not_charge():
    t = attach()
    submit(t)
    complete(t)
    assert snapshot(t).phase == "delivery_ready"
    balance(t, used=0, reserved=1)
    assert store.query_usage_count(seed=t.seed) == 0


def test_tc_009_incomplete_downstream_transfer_preserves_recoverable_result():
    t = attach()
    submit(t)
    complete(t)
    assert not t.m.finish_delivery(t.attempt, complete=False, now=NOW + 61)
    assert snapshot(t).result_body == "Complete research report"
    balance(t, used=0, reserved=1)
    assert t.m.finish_delivery(t.attempt, complete=True, now=NOW + 62)
    balance(t, used=1, reserved=0)


def test_tc_008_duplicate_delivery_settles_and_records_usage_once():
    t = attach()
    submit(t)
    complete(t)
    assert t.m.finish_delivery(t.attempt, complete=True, now=NOW + 61)
    for _ in range(3):
        assert not t.m.finish_delivery(t.attempt, complete=True, now=NOW + 62)
        complete(t, now=NOW + 63)
    balance(t, used=1, reserved=0)
    assert store.query_usage_count(seed=t.seed) == 1
    assert snapshot(t).settlement == "settled"


@pytest.mark.parametrize("target", ["usage_events", "trial_grants"])
def test_tc_008_settlement_usage_and_task_terminal_are_one_transaction(target):
    t = attach()
    submit(t)
    complete(t)
    event = "INSERT" if target == "usage_events" else "UPDATE"
    with store._connect() as conn:
        conn.execute(f"CREATE TRIGGER reject_settlement BEFORE {event} ON {target} "
                     "BEGIN SELECT RAISE(ABORT, 'injected durable write failure'); END")
    try:
        result = t.m.finish_delivery(t.attempt, complete=True, now=NOW + 61)
        assert result is False
    except store.StoreError:
        pass
    balance(t, used=0, reserved=1)
    assert store.query_usage_count(seed=t.seed) == 0
    assert snapshot(t).settlement == "reserved"
    with store._connect() as conn:
        conn.execute("DROP TRIGGER reject_settlement")
    assert t.m.finish_delivery(t.attempt, complete=True, now=NOW + 62)
    balance(t, used=1, reserved=0)
    assert store.query_usage_count(seed=t.seed) == 1


def test_tc_009_known_failure_releases_once_and_ends_dependency():
    t = attach()
    submit(t)
    t.m.fail(t.attempt, t.lease, reason="upstream_failed", execution_ended=True, now=NOW + 10)
    t.m.fail(t.attempt, t.lease, reason="upstream_failed", execution_ended=True, now=NOW + 11)
    balance(t, used=0, reserved=0)
    assert snapshot(t).settlement == "released"
    assert not snapshot(t).depends_on_account


def test_tc_009_research_enters_reconciliation_at_thirty_minutes_without_progress():
    t = attach()
    submit(t)
    reconcile(t, NOW + 30 * MINUTE - 1)
    assert snapshot(t).phase == "running"
    reconcile(t, NOW + 30 * MINUTE)
    assert snapshot(t).phase == "unknown"
    assert snapshot(t).unknown_since == NOW + 30 * MINUTE
    balance(t, used=0, reserved=1)


def test_tc_009_research_unknown_releases_at_two_hours_not_earlier():
    t = attach()
    submit(t)
    observe(t, "unknown", now=NOW + 10)
    reconcile(t, NOW + 10 + 2 * HOUR - 1)
    balance(t, used=0, reserved=1)
    reconcile(t, NOW + 10 + 2 * HOUR)
    balance(t, used=0, reserved=0)
    assert snapshot(t).settlement == "released"
    assert snapshot(t).execution_unknown and snapshot(t).depends_on_account


def test_tc_009_repeated_unknown_observations_do_not_restart_fault_clock():
    t = attach()
    submit(t)
    observe(t, "unknown", now=NOW + 10)
    for elapsed in (HOUR, 90 * MINUTE, 2 * HOUR - 1):
        observe(t, "unknown", now=NOW + 10 + elapsed)
    assert snapshot(t).unknown_since == NOW + 10
    reconcile(t, NOW + 10 + 2 * HOUR)
    balance(t, used=0, reserved=0)


def test_tc_009_authoritative_new_progress_resets_unknown_interval():
    t = attach()
    submit(t)
    observe(t, "unknown", now=NOW + 10)
    observe(t, "running", now=NOW + HOUR)
    assert snapshot(t).unknown_since is None
    assert snapshot(t).last_progress_at == NOW + HOUR
    observe(t, "unknown", now=NOW + HOUR + 10)
    reconcile(t, NOW + 2 * HOUR + 10)
    balance(t, used=0, reserved=1)
    reconcile(t, NOW + 3 * HOUR + 10)
    balance(t, used=0, reserved=0)


def test_tc_009_normally_progressing_research_has_no_total_duration_cutoff():
    t = attach()
    submit(t)
    for elapsed in range(20 * MINUTE, 5 * HOUR, 20 * MINUTE):
        observe(t, "running", now=NOW + elapsed)
        reconcile(t, NOW + elapsed + 1)
        balance(t, used=0, reserved=1)
    complete(t, now=NOW + 5 * HOUR)
    assert t.m.finish_delivery(t.attempt, complete=True, now=NOW + 5 * HOUR + 1)
    balance(t, used=1, reserved=0)


def test_tc_009_ordinary_unknown_has_ten_minute_bound():
    t = attach(kind="chat")
    submit(t)
    observe(t, "unknown", now=NOW + 10)
    reconcile(t, NOW + 10 + 10 * MINUTE - 1)
    balance(t, used=0, reserved=1)
    reconcile(t, NOW + 10 + 10 * MINUTE)
    balance(t, used=0, reserved=0)
    assert snapshot(t).execution_unknown


def test_tc_009_late_success_after_refund_never_revives_or_recharges_attempt():
    t = attach()
    submit(t)
    observe(t, "unknown", now=NOW + 10)
    reconcile(t, NOW + 10 + 2 * HOUR)
    complete(t, now=NOW + 3 * HOUR)
    assert not t.m.finish_delivery(t.attempt, complete=True, now=NOW + 3 * HOUR + 1)
    balance(t, used=0, reserved=0)
    assert snapshot(t).settlement == "released"
    assert store.query_usage_count(seed=t.seed) == 0
    assert not snapshot(t).execution_unknown and not snapshot(t).depends_on_account


def test_tc_010_result_deadline_is_from_upstream_completion_not_admission():
    t = attach()
    submit(t)
    complete(t, now=NOW + 5 * HOUR)
    s = snapshot(t)
    assert s.upstream_completed_at == NOW + 5 * HOUR
    assert s.result_expires_at == NOW + 5 * HOUR + DAY
    reconcile(t, NOW + DAY)
    balance(t, used=0, reserved=1)


def test_tc_010_recoverable_result_retains_reservation_until_exact_24h_boundary():
    t = attach(spent=2)
    submit(t)
    complete(t)
    reconcile(t, NOW + MINUTE + DAY - 1)
    balance(t, used=2, reserved=1)
    assert snapshot(t).result_body == "Complete research report"
    reconcile(t, NOW + MINUTE + DAY)
    balance(t, used=2, reserved=0)
    assert snapshot(t).phase == "delivery_expired"
    assert snapshot(t).result_body is None
    assert not snapshot(t).depends_on_account


def test_tc_010_delivery_at_expiry_cannot_charge_even_without_scheduled_cleanup():
    t = attach()
    submit(t)
    complete(t)
    assert not t.m.finish_delivery(t.attempt, complete=True, now=NOW + MINUTE + DAY)
    balance(t, used=0, reserved=0)
    assert snapshot(t).phase == "delivery_expired"


@pytest.mark.parametrize("result", [
    {"result_id": "upstream-result-id"},
    {"upstream_result_url": "https://synthetic.example/report?expires=soon"},
    {"result_body": "   "},
])
def test_tc_010_id_url_or_empty_text_is_not_a_reliable_recoverable_copy(result):
    t = attach()
    submit(t)
    observe(t, "completed", now=NOW + MINUTE, **result)
    assert snapshot(t).phase != "delivery_ready"
    assert snapshot(t).result_body is None
    # Known completion without delivery recovery cannot pin quota for 24h.
    reconcile(t, NOW + MINUTE + 2 * HOUR + 30 * MINUTE)
    balance(t, used=0, reserved=0)
    assert not snapshot(t).depends_on_account


def test_tc_010_reliable_text_copy_releases_account_dependency_before_delivery():
    t = attach()
    submit(t)
    complete(t)
    assert not snapshot(t).depends_on_account
    assert not snapshot(t).execution_unknown
    balance(t, used=0, reserved=1)


def test_tc_010_completed_delivery_remains_charged_after_archive_expiry():
    t = attach()
    submit(t)
    complete(t)
    assert t.m.finish_delivery(t.attempt, complete=True, now=NOW + MINUTE + 1)
    reconcile(t, NOW + MINUTE + DAY)
    assert snapshot(t).result_body is None
    assert snapshot(t).settlement == "settled"
    t.m.fail(t.attempt, t.lease, reason="archive_unavailable", execution_ended=True,
             now=NOW + MINUTE + DAY + 1)
    balance(t, used=1, reserved=0)
    assert store.query_usage_count(seed=t.seed) == 1
    assert not snapshot(t).depends_on_account


def test_tc_010_result_and_completion_timestamp_survive_new_interpreter():
    t = attach()
    submit(t)
    complete(t)
    result = child('''
import json, sys
from utils import experience_tasks as m
s = m.get_task(sys.argv[1])
print(json.dumps({"body": s.result_body, "completed": s.upstream_completed_at,
                  "expires": s.result_expires_at, "settlement": s.settlement}))
''', t.attempt)
    assert result == {"body": "Complete research report", "completed": NOW + MINUTE,
                      "expires": NOW + MINUTE + DAY, "settlement": "reserved"}


def test_tc_009_result_before_status_and_late_running_do_not_lose_completion():
    t = attach()
    assert t.m.record_submission(t.attempt, t.lease, now=NOW)
    complete(t)
    observe(t, "running", now=NOW + MINUTE + 10,
            conversation_id="conversation-original", upstream_task_id="research-original")
    complete(t, now=NOW + MINUTE + 20)
    s = snapshot(t)
    assert s.phase == "delivery_ready"
    assert s.upstream_completed_at == NOW + MINUTE
    assert s.result_expires_at == NOW + MINUTE + DAY
    assert s.result_body == "Complete research report"
    assert t.m.finish_delivery(t.attempt, complete=True, now=NOW + MINUTE + 30)
    balance(t, used=1, reserved=0)
