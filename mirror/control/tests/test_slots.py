"""槽位：绑定、排队、自动恢复。

这一份只测业务站这一侧（写库 + 排队）。真正调 webchat 的是宿主 worker，
它的行为用一个假 HTTP 端点测（`deploy/chatshare-slot-worker` 的测试在
`tests/test_slot_worker.py`，不需要网络）。
"""
from __future__ import annotations

import pytest

from mirror_control import accounts, audit, clock, slots
from tests.conftest import add_account

SLOT = "vm-pro-dual"
WEBCHAT = "http://127.0.0.1:8792"


def _account(db, account_id: str = "acc-1") -> str:
    add_account(db, account_id)
    db.write_now(lambda c: accounts.put_credentials_on(
        c, account_id, session_token="st", user_agent="UA"))
    return account_id


def test_绑定槽位会排一次导出_并且记审计(db, at):
    _account(db)
    queued = db.write_now(lambda c: slots.set_slot_on(
        c, "acc-1", SLOT, WEBCHAT, "pro", "rt-value", "boss", at))
    assert queued is True

    row = db.read_now(lambda c: accounts.get_on(c, "acc-1"))
    assert (row["slot_id"], row["slot_webchat"], row["slot_webchat_id"]) \
        == (SLOT, WEBCHAT, "pro")
    assert row["codex_rt"] == "rt-value"
    assert row["slot_state"] == "unverified"

    jobs = db.read_now(lambda c: slots.jobs_on(c, "acc-1"))
    assert [job["kind"] for job in jobs] == [slots.EXPORT]
    assert jobs[0]["state"] == "queued"

    actions = [r["action"] for r in db.read_now(lambda c: c.execute(
        "SELECT action FROM audit_events").fetchall())]
    assert audit.ACCOUNT_STATE in actions
    # **RT 不进审计**：它是凭据。
    detail = db.read_now(lambda c: c.execute(
        "SELECT detail FROM audit_events WHERE action=?", (audit.ACCOUNT_STATE,)
    ).fetchone()["detail"])
    assert "rt-value" not in detail


def test_同号同种作业只有一个在队列里(db, at):
    _account(db)
    first = db.write_now(lambda c: slots.enqueue_on(c, "acc-1", slots.EXPORT, "", at))
    second = db.write_now(lambda c: slots.enqueue_on(c, "acc-1", slots.EXPORT, "", at))
    assert first is not None and second is None


def test_认领是原子的_同一个作业不会被领两次(db, at):
    _account(db)
    db.write_now(lambda c: slots.enqueue_on(c, "acc-1", slots.EXPORT, "", at))
    job = db.write_now(lambda c: slots.claim_next_on(c, at))
    assert job is not None and job["state"] == "running"
    assert db.read_now(lambda c: slots.claim_next_on(c, at)) is None
    db.write_now(lambda c: slots.finish_on(c, job["id"], True, "ok", at, worker_token=job["worker_token"]))
    row = db.read_now(lambda c: c.execute(
        "SELECT state, detail FROM slot_jobs WHERE id=?", (job["id"],)).fetchone())
    assert row["state"] == "done" and row["detail"] == "ok"


def test_留空_RT_表示不改(db, at):
    _account(db)
    db.write_now(lambda c: slots.set_slot_on(
        c, "acc-1", SLOT, WEBCHAT, "pro", "rt-value", "boss", at))
    db.write_now(lambda c: slots.set_slot_on(
        c, "acc-1", SLOT, WEBCHAT, "pro", "", "boss", at))
    assert db.read_now(lambda c: accounts.get_on(c, "acc-1"))["codex_rt"] == "rt-value"


def test_解绑不动凭据(db, at):
    _account(db)
    before = db.read_now(lambda c: c.execute(
        "SELECT MAX(version) v FROM account_credentials WHERE account_id='acc-1'"
    ).fetchone()["v"])
    db.write_now(lambda c: slots.set_slot_on(
        c, "acc-1", SLOT, WEBCHAT, "pro", "", "boss", at))
    db.write_now(lambda c: slots.clear_slot_on(c, "acc-1", "boss", at))
    row = db.read_now(lambda c: accounts.get_on(c, "acc-1"))
    assert row["slot_id"] == ""
    after = db.read_now(lambda c: c.execute(
        "SELECT MAX(version) v FROM account_credentials WHERE account_id='acc-1'"
    ).fetchone()["v"])
    assert after == before


def test_槽位字段不合法就拒(db, at):
    _account(db)
    with pytest.raises(ValueError):
        db.write_now(lambda c: slots.set_slot_on(
            c, "acc-1", "bad slot", WEBCHAT, "pro", "", "boss", at))
    with pytest.raises(ValueError):
        db.write_now(lambda c: slots.set_slot_on(
            c, "acc-1", SLOT, "ftp://x", "pro", "", "boss", at))
    with pytest.raises(ValueError):
        db.write_now(lambda c: slots.set_slot_on(
            c, "acc-1", SLOT, WEBCHAT, "", "", "boss", at))


def test_一个槽位只能挂一个号(db, at):
    _account(db, "acc-1")
    _account(db, "acc-2")
    db.write_now(lambda c: slots.set_slot_on(
        c, "acc-1", SLOT, WEBCHAT, "pro", "", "boss", at))
    with pytest.raises(Exception):
        db.write_now(lambda c: slots.set_slot_on(
            c, "acc-2", SLOT, WEBCHAT, "pro", "", "boss", at))


def test_坏掉的槽位号会自动排导出_但有上限(db, at):
    from mirror_control import health
    _account(db)
    db.write_now(lambda c: slots.set_slot_on(
        c, "acc-1", SLOT, WEBCHAT, "pro", "", "boss", at))
    db.write_now(lambda c: health.record_on(c, "acc-1", {
        "page": 200, "api": 401, "signed_in": False, "challenge": False,
        "exit_ip": "", "error": ""}, at))
    # 先清掉绑定槽位时排的那一条，只看自动恢复。
    db.write_now(lambda c: c.execute("DELETE FROM slot_jobs"))

    assert db.write_now(lambda c: slots.recover_on(c, at)) == ["acc-1"]
    # 把这一次跑完（worker 会这样做），再试一次：**限速看的是「上一次导出」，
    # 不是「队列里还有没有」**。队列去重会掩盖限速的缺失，所以这里必须先
    # finish，否则删掉限速也测不出来（变异 SL9 抓住的就是这件事）。
    job = db.write_now(lambda c: slots.claim_next_on(c, at))
    db.write_now(lambda c: slots.finish_on(c, job["id"], True, "ok", at, worker_token=job["worker_token"]))
    assert db.read_now(lambda c: slots.recover_on(c, at + clock.MINUTE)) == [], \
        "30 分钟内不再排"


def test_自动恢复只碰槽位号(db, at):
    from mirror_control import health
    _account(db)
    db.write_now(lambda c:c.execute("UPDATE accounts SET slot_id='' WHERE account_id='acc-1'"))
    db.write_now(lambda c: health.record_on(c, "acc-1", {
        "page": 200, "api": 401, "signed_in": False, "challenge": False,
        "exit_ip": "", "error": ""}, at))
    assert db.read_now(lambda c: slots.recover_on(c, at)) == []


def test_槽位中继出口只建一条(db, at):
    first = db.write_now(lambda c: slots.ensure_relay_egress_on(
        c, "socks5://172.20.0.1:11180", "worker", at))
    second = db.write_now(lambda c: slots.ensure_relay_egress_on(
        c, "socks5://172.20.0.1:11180", "worker", at))
    assert first == second


@pytest.mark.parametrize("ok", [False, True])
def test_failed_recovery_also_observes_thirty_minute_attempt_gap(db, at, ok):
    from mirror_control import health
    _account(db)
    db.write_now(lambda c: slots.set_slot_on(c, "acc-1", SLOT, WEBCHAT, "pro", "", "boss", at))
    db.write_now(lambda c: health.record_on(c, "acc-1", {
        "page": 200, "api": 401, "signed_in": False, "challenge": False,
        "exit_ip": "", "error": ""}, at))
    job = db.write_now(lambda c: slots.claim_next_on(c, at))
    db.write_now(lambda c: slots.finish_on(c, job["id"], ok, "result", at+5, worker_token=job["worker_token"]))
    assert db.write_now(lambda c: slots.recover_on(c, at+slots.RECOVERY_GAP-1)) == []
    assert db.write_now(lambda c: slots.recover_on(c, at+slots.RECOVERY_GAP)) == ["acc-1"]

@pytest.mark.parametrize('health_offset,ok,expected', [
    (-1, True, False),  # full export began after the old bad observation
    (0, True, True),   # same-second ordering is unknown
    (2, True, True),   # a new failure during export must not be hidden
    (6, True, True),   # failure after export completion
    (-1, False, True), # failed validation never resolves an old observation
])
def test_recovery_ignores_only_health_older_than_successful_export(db, at, health_offset, ok, expected):
    from mirror_control import health
    _account(db)
    db.write_now(lambda c: slots.set_slot_on(c, 'acc-1', SLOT, WEBCHAT, 'pro', '', 'boss', at))
    db.write_now(lambda c: health.record_on(c, 'acc-1', {
        'page': 200, 'api': 401, 'signed_in': False, 'challenge': False,
        'exit_ip': '', 'error': ''}, at + health_offset))
    job = db.write_now(lambda c: slots.claim_next_on(c, at))
    db.write_now(lambda c: slots.finish_on(c, job['id'], ok, 'result', at+5, worker_token=job['worker_token']))
    before = dict(db.read_now(lambda c: c.execute('SELECT * FROM account_health').fetchone()))
    assert db.write_now(lambda c: slots.recover_on(c, at+slots.RECOVERY_GAP)) == (['acc-1'] if expected else [])
    assert dict(db.read_now(lambda c: c.execute('SELECT * FROM account_health').fetchone())) == before


def test_newer_failed_export_is_not_hidden_by_older_success(db, at):
    from mirror_control import health
    _account(db)
    db.write_now(lambda c: slots.set_slot_on(c, 'acc-1', SLOT, WEBCHAT, 'pro', '', 'boss', at))
    db.write_now(lambda c: health.record_on(c, 'acc-1', {
        'page': 200, 'api': 401, 'signed_in': False}, at-1))
    first = db.write_now(lambda c: slots.claim_next_on(c, at))
    db.write_now(lambda c: slots.finish_on(c, first['id'], True, 'ok', at+1, worker_token=first['worker_token']))
    db.write_now(lambda c: slots.enqueue_on(c, 'acc-1', slots.EXPORT, 'manual refresh', at+2))
    latest = db.write_now(lambda c: slots.claim_next_on(c, at+2))
    db.write_now(lambda c: slots.finish_on(c, latest['id'], False, 'export_failed', at+3, worker_token=latest['worker_token']))
    assert db.write_now(lambda c: slots.recover_on(c, at+2+slots.RECOVERY_GAP)) == ['acc-1']
