"""Review of 3520a031: the public health loop and gate under production shape.

Each test is one reviewer scenario (review-feedback-fixes-3520a031.md) that
passed on 3520a031 with the wrong outcome. Accounts and timings are synthetic.
"""
import logging

import pytest
from carpool.errors import SoldOut

from carpool import clock, health, heartbeat, mirror, public_health
from carpool import public_benefit as pb
from carpool import public_breaker as br
from tests.conftest import add_account

OK = {'page': 200, 'api': 200, 'signed_in': True, 'identity_verified': True,
      'plan_type': 'plus', 'plan_status': 200, 'bearer': True, 'exit_ip': ''}
# Signed-in page, /me 200, plan check asked with a bearer but no plan: session_dead.
FALSE_DEAD = dict(OK, identity_verified=False, plan_type='')
# Page downgraded to the anonymous shell while /me still answers 200.
SOFT_LIMITED = dict(OK, signed_in=False)


@pytest.fixture(autouse=True)
def gate_on(monkeypatch):
    """These tests exercise the gate; production starts with the default ``off``.
    Tests that need another mode set it themselves.

    P0.4: the public health loop defaults to on; the switch is tested separately.
    """
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')


def visitor(db, at):
    return db.write_now(lambda c: pb.create_visitor_on(c, at))


def acquire(db, at, tier='plus'):
    token = visitor(db, at)
    return db.write_now(lambda c: pb.acquire_on(c, token, tier, at, queue_enabled=False))


def health_row(db, account):
    return db.read_now(lambda c: dict(c.execute(
        'SELECT * FROM account_health WHERE account_id=?', (account,)).fetchone()))


def seed_stale(db, at, free_first=600):
    """Production shape on 2026-11-03: every account carries an old ok row (newest 56 h old)."""
    def seed(c):
        for (aid,) in c.execute('SELECT account_id FROM accounts').fetchall():
            due = at - 2 * 86400 + 7200 - (free_first if aid.startswith('free') else 0)
            c.execute("INSERT INTO account_health(account_id,state,checked_at,next_due_at) VALUES (?,'ok',?,?)",
                      (aid, at - 2 * 86400, due))
    db.write_now(seed)


def fake_mirror(monkeypatch, answer):
    calls = []

    async def probe(account_id, where=''):
        calls.append((clock.now(), account_id))
        return answer(account_id, len(calls)) if callable(answer) else answer
    monkeypatch.setattr(mirror, 'probe', probe)
    return calls


async def run(db, start, minutes, step=1, requested=None):
    for k in range(0, minutes, step):
        with clock.frozen(start + 60 * k):
            await public_health.tick(db, requested if (requested and k == 0) else set())


# ---------------------------------------------------------------- (1) F1: Free never starves Plus/Pro

async def test_four_free_accounts_do_not_starve_paid_probes(db, at, monkeypatch):
    """Free is now in the public cadence, but BATCH cannot starve the paid tiers.

    Free was outside the loop when this F1 test was written. The requirement
    changed: Free is offered to visitors, so it must be probed. The batch still
    rotates, so every tier is probed within 24 h instead of Free consuming
    every tick forever.
    """
    calls = fake_mirror(monkeypatch, OK)
    with clock.frozen(at):
        for n in range(4):
            add_account(db, f'free-{n}', tier='free', purpose='free', at=at)
        for n in range(3):
            add_account(db, f'plus-{n}', at=at)
        seed_stale(db, at)
        assert db.read_now(lambda c: health.due_on(c, at, tiers=br.TIERS))[:4] == [
            'free-0', 'free-1', 'free-2', 'free-3']
        # Without a tier filter the shared helper is unchanged (commercial loop).
        assert db.read_now(lambda c: health.due_on(c, at))[:4] == ['free-0', 'free-1', 'free-2', 'free-3']
    await run(db, at, 24 * 60, step=5)
    probed = {a for _, a in calls}
    assert probed == {'free-0', 'free-1', 'free-2', 'free-3', 'plus-0', 'plus-1', 'plus-2'}
    assert all(health_row(db, f'free-{n}')['checked_at'] > at - 2 * 86400 for n in range(4))


async def test_free_with_an_old_unhealthy_row_is_reprobed_and_cleared(db, at, monkeypatch):
    """F5 residual, new cadence: a stale Free `session_dead` row now holds the
    account out until the loop re-probes it — and the loop can clear it."""
    calls = fake_mirror(monkeypatch, OK)
    with clock.frozen(at):
        add_account(db, 'free-1', tier='free', purpose='free', at=at)
        db.write_now(lambda c: c.execute(
            "INSERT INTO account_health(account_id,state,checked_at,next_due_at) VALUES ('free-1','session_dead',?,?)",
            (at - 86400, at - 86400 + 7200)))
        for mode in ('shadow', 'enforce'):
            monkeypatch.setenv('CARPOOL_BREAKER_MODE', mode)
            assert db.read_now(lambda c: br.held_out_on(c)) == {'free-1'}
            assert db.read_now(lambda c: br.unavailable_tiers_on(c, set())) == ['free']
        with pytest.raises(SoldOut):
            acquire(db, at, 'free')
    await run(db, at, 10, step=5)
    assert 'free-1' in {a for _, a in calls}
    assert health_row(db, 'free-1')['state'] == 'ok'
    with clock.frozen(at + 600):
        assert acquire(db, at + 600, 'free').account_id == 'free-1'


# ---------------------------------------------------------------- (2) F2: gate stays, false verdicts recover

async def test_one_false_session_dead_recovers_within_minutes_in_shadow(db, at, monkeypatch):
    """F2: one wrong session_dead held a healthy Plus out for 7358 s with no re-probe, in shadow too."""
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
    calls = fake_mirror(monkeypatch, lambda account, n: FALSE_DEAD if n == 1 else OK)
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        await public_health.tick(db, set())
        assert health_row(db, 'plus-1')['state'] == 'session_dead'
        # The gate still holds in shadow: no new admission onto a dead-looking account.
        with pytest.raises(SoldOut):
            acquire(db, at)
    await run(db, at + 60, 10)
    assert [t - at for t, _ in calls] == [0, public_health.BREAKER_RECHECK]
    assert health_row(db, 'plus-1')['state'] == 'ok'
    with clock.frozen(at + 600):
        # Admission itself needs a slot snapshot synced within 15 minutes (serviceability).
        assert acquire(db, at + 600).account_id == 'plus-1'


async def test_free_batch_plus_one_false_dead_plus_recovers_within_48h(db, at, monkeypatch):
    """F1 + F2: 4 Free + 1 Plus with one false session_dead: 0 probes and held for 48 h on 3520a031."""
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
    calls = fake_mirror(monkeypatch, OK)
    with clock.frozen(at):
        for n in range(4):
            add_account(db, f'free-{n}', tier='free', purpose='free', at=at)
        add_account(db, 'plus-1', at=at)
        seed_stale(db, at)
        db.write_now(lambda c: c.execute(
            "UPDATE account_health SET state='session_dead',checked_at=?,next_due_at=? WHERE account_id='plus-1'",
            (at - 60, at - 60 + 7200)))
        assert db.read_now(lambda c: br.held_out_on(c)) == {'plus-1'}
    await run(db, at, 48 * 60, step=5)
    first = calls[0][0] - at
    assert first <= public_health.BREAKER_RECHECK + 60
    assert {a for _, a in calls} == {
        'plus-1', 'free-0', 'free-1', 'free-2', 'free-3'}
    with clock.frozen(at + 48 * 3600):
        assert db.read_now(lambda c: br.held_out_on(c)) == set()
        assert db.read_now(lambda c: br.unavailable_tiers_on(c, set())) == []


async def test_truly_dead_account_stays_held_through_rechecks_and_inconclusive_results(db, at, monkeypatch):
    """Protection is unchanged: a dead account is re-probed every 5 min, stays dead, and a transient
    mirror/upstream failure during a recheck does not put it back into admission."""
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
    dead = dict(OK, signed_in=False, api=401, identity_verified=False, plan_type='')
    flaky = {3: None, 4: dict(OK, api=503, plan_status=0, identity_verified=False)}
    calls = fake_mirror(monkeypatch, lambda account, n: flaky.get(n, dead))
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        await public_health.tick(db, set())
    for k in range(1, 7):
        await run(db, at + k * public_health.BREAKER_RECHECK, 1)
        row = health_row(db, 'plus-1')
        assert row['state'] == 'session_dead', (k, row['state'])
        with clock.frozen(at + k * public_health.BREAKER_RECHECK), pytest.raises(SoldOut):
            acquire(db, at + k * public_health.BREAKER_RECHECK)
    assert len(calls) == 7
    events = db.read_now(lambda c: [r[0] for r in c.execute(
        "SELECT state FROM account_health_events WHERE account_id='plus-1' ORDER BY id")])
    assert 'upstream_error' in events  # the inconclusive answer is still on record


async def test_off_mode_still_schedules_auth_gate_rechecks(db, at, monkeypatch):
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        db.write_now(lambda c: c.execute(
            "INSERT INTO account_health(account_id,state,checked_at,next_due_at) VALUES ('plus-1','session_dead',?,?)",
            (at - 600, at + 7200)))
        assert db.read_now(lambda c: br.recheck_due_on(c, at, 300, current_mode='off')) == ['plus-1']
        assert db.read_now(lambda c: br.recheck_due_on(c, at, 300, current_mode='shadow')) == ['plus-1']


# ---------------------------------------------------------------- (3) F3: soft limit never escalates via rechecks

async def test_soft_limit_does_not_escalate_to_anonymous_credential_via_rechecks(db, at, monkeypatch):
    """F3: two anonymous-document signals put a soft-limited Plus on the 5 min recheck; the third
    soft_limited recheck became anonymous_credential at minute 10 and was held out, in shadow."""
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
    calls = fake_mirror(monkeypatch, SOFT_LIMITED)
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        db.write_now(lambda c: c.execute(
            "INSERT INTO account_health(account_id,state,checked_at,next_due_at) VALUES ('plus-1','ok',?,?)",
            (at - 600, at + 6600)))
        for n in range(2):
            db.write_now(lambda c: br.signal_on(c, 'plus-1', 'anonymous_document', 'pb-1', at + n))
    await run(db, at, 100, requested={'plus-1'})
    assert len(calls) >= 15
    row = health_row(db, 'plus-1')
    assert row['state'] == 'soft_limited' and row['consecutive_bad'] == 0
    with clock.frozen(at + 100 * 60):
        assert db.read_now(lambda c: br.held_out_on(c)) == set()
        assert db.read_now(lambda c: br.unavailable_tiers_on(c, set())) == []


async def test_cadence_probes_still_escalate_a_persistently_anonymous_account(db, at, monkeypatch):
    """The original rule stays: anonymous for several normal-cadence probes -> anonymous_credential."""
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
    fake_mirror(monkeypatch, SOFT_LIMITED)
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
    states = []
    for n in range(3):
        with clock.frozen(at + n * 7 * 3600):
            await public_health.tick(db, set())
            states.append(health_row(db, 'plus-1')['state'])
    assert states == ['soft_limited', 'soft_limited', 'anonymous_credential']



async def test_rechecks_do_not_postpone_cadence_escalation(db, at, monkeypatch):
    """Rechecks keep checked_at fresh but must not push next_due_at: an account that stays
    anonymous still escalates on the normal 2 h cadence while the breaker keeps rechecking it."""
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
    calls = fake_mirror(monkeypatch, SOFT_LIMITED)
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        db.write_now(lambda c: c.execute(
            "INSERT INTO account_health(account_id,state,checked_at,next_due_at) VALUES ('plus-1','ok',?,?)",
            (at - 600, at + 6600)))
        for n in range(2):
            db.write_now(lambda c: br.signal_on(c, 'plus-1', 'anonymous_document', 'pb-1', at + n))
    await run(db, at, 7 * 60, step=5, requested={'plus-1'})
    assert len(calls) > 60  # rechecked every 5 minutes throughout
    assert health_row(db, 'plus-1')['state'] == 'anonymous_credential'
    with clock.frozen(at + 7 * 3600):
        assert db.read_now(lambda c: br.held_out_on(c)) == {'plus-1'}

# ---------------------------------------------------------------- (4) F4a: new site, old mirror

async def test_old_mirror_probe_shape_is_inconclusive_not_dead(db, at, monkeypatch):
    """F4a: a 91fc9b0b mirror asks the plan without a bearer and reports no `bearer` field. The new
    site judged both healthy Plus accounts session_dead and showed Plus unavailable."""
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
    old_shape = {'page': 200, 'api': 200, 'signed_in': True, 'identity_verified': False,
                 'plan_type': '', 'plan_status': 200, 'exit_ip': ''}
    fake_mirror(monkeypatch, old_shape)
    with clock.frozen(at):
        for a in ('plus-1', 'plus-2'):
            add_account(db, a, at=at)
        await public_health.tick(db, set())
        states = db.read_now(lambda c: dict(c.execute('SELECT account_id,state FROM account_health')))
        assert states == {'plus-1': 'probe_failed', 'plus-2': 'probe_failed'}
        assert db.read_now(lambda c: br.held_out_on(c)) == set()
        assert acquire(db, at).account_id in ('plus-1', 'plus-2')
        assert db.read_now(lambda c: br.unavailable_tiers_on(c, set())) == []


# ---------------------------------------------------------------- (b) egress drift must not keep a recovered account held

DRIFTED = '198.51.100.7'   # documentation range; the fixture egress approves 192.0.2.1


def held_with_breaker(db, at, state='session_dead'):
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        db.write_now(lambda c: c.execute(
            "INSERT INTO account_health(account_id,state,checked_at,next_due_at) VALUES ('plus-1',?,?,?)",
            (state, at - 600, at + 7200)))
        for n in range(2):
            db.write_now(lambda c: br.signal_on(c, 'plus-1', 'anonymous_document', 'pb-1', at + n))
        assert db.read_now(lambda c: br.held_out_on(c)) == {'plus-1'}


async def test_healthy_session_through_drifted_egress_releases_the_hold(db, at, monkeypatch):
    """Review: a held account whose recheck saw a healthy session but a different exit IP was
    recorded egress_drift, which neither cleared the gate (only ok did) nor the breaker: held for
    as long as the drift lasted. Drift stays flagged for a person, but it is not a dead session."""
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
    fake_mirror(monkeypatch, dict(OK, exit_ip=DRIFTED))
    held_with_breaker(db, at)
    await run(db, at, 10)
    row = health_row(db, 'plus-1')
    assert row['state'] == 'egress_drift' and DRIFTED in row['detail']
    assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_account_breaker').fetchone()[0]) == 0
    with clock.frozen(at + 600):
        assert db.read_now(lambda c: br.held_out_on(c)) == set()
        assert db.read_now(lambda c: br.unavailable_tiers_on(c, set())) == []


@pytest.mark.parametrize('answer', [
    dict(OK, exit_ip=DRIFTED, signed_in=False, api=401, identity_verified=False, plan_type=''),  # dead
    dict(SOFT_LIMITED, exit_ip=DRIFTED),                                                          # soft limit
])
async def test_drift_does_not_release_a_session_that_is_not_healthy(db, at, monkeypatch, answer):
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
    fake_mirror(monkeypatch, answer)
    held_with_breaker(db, at)
    await run(db, at, 10)
    assert health_row(db, 'plus-1')['state'] in br.UNHEALTHY
    assert db.read_now(lambda c: br.held_out_on(c)) == {'plus-1'}


# ---------------------------------------------------------------- P0.4: loop switch


async def test_public_health_loop_defaults_on_and_probes(db, at, monkeypatch):
    """未设置开关时，公益循环保持部署前行为：正常探测并写 account_health。"""
    monkeypatch.delenv(public_health.LOOP_ENV, raising=False)
    calls = fake_mirror(monkeypatch, OK)
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        tally = await public_health.tick(db, set())
    assert calls and calls[0][1] == 'plus-1'
    assert tally == {'ok': 1}
    assert db.read_now(lambda c: c.execute(
        "SELECT state FROM account_health WHERE account_id='plus-1'"
    ).fetchone()[0]) == 'ok'


async def test_public_health_loop_explicit_off_does_no_work(db, at, monkeypatch):
    """显式关闭时才停：不探测、不写 account_health、也不打心跳。"""
    monkeypatch.setenv(public_health.LOOP_ENV, '0')
    calls = fake_mirror(monkeypatch, OK)
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        requested = {'plus-1'}
        assert await public_health.tick(db, requested) == {}
        assert requested == set(), "关闭时也要清掉排队请求，避免无限累积"
        assert db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) FROM account_health").fetchone()[0]) == 0
        assert db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) FROM heartbeat WHERE name=?",
            (heartbeat.HEALTH,)).fetchone()[0]) == 0
    assert calls == []


def test_startup_log_reports_loop_switch(monkeypatch, caplog):
    """启动日志必须明确写出循环现在是开还是关。"""
    monkeypatch.delenv(public_health.LOOP_ENV, raising=False)
    with caplog.at_level(logging.INFO, logger='carpool.public_health'):
        public_health.announce()
    assert 'loop=on' in caplog.text
    caplog.clear()
    monkeypatch.setenv(public_health.LOOP_ENV, '0')
    with caplog.at_level(logging.INFO, logger='carpool.public_health'):
        public_health.announce()
    assert 'loop=off' in caplog.text


# ---------------------------------------------------------------- (a) default mode is off

def test_unset_or_unknown_mode_is_off(monkeypatch):
    """Unknown configuration disables passive signals; authentication isolation is independent."""
    monkeypatch.delenv('CARPOOL_BREAKER_MODE', raising=False)
    assert br.mode() == 'off'
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'bogus')
    assert br.mode() == 'off'
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', ' Shadow ')
    assert br.mode() == 'shadow'


async def test_off_mode_records_and_holds_confirmed_auth_failure(db, at, monkeypatch):
    """Off disables passive signals, but confirmed probe failures remain held."""
    monkeypatch.delenv('CARPOOL_BREAKER_MODE', raising=False)
    calls = fake_mirror(monkeypatch, FALSE_DEAD)
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        await public_health.tick(db, set())
        assert calls and health_row(db, 'plus-1')['state'] == 'session_dead'
        assert db.read_now(lambda c: br.held_out_on(c)) == {'plus-1'}
        with pytest.raises(SoldOut):
            acquire(db, at)
        assert db.write_now(lambda c: br.signal_on(c, 'plus-1', 'anonymous_document', 's', at)) == ''


@pytest.mark.parametrize('result',[None,dict(OK,api=500),dict(OK,api=403)])
async def test_existing_api401_stays_held_until_verified_ok(db,at,monkeypatch,result):
    monkeypatch.setenv('CARPOOL_BREAKER_MODE','off')
    with clock.frozen(at):
        add_account(db,'plus-1',at=at)
        db.write_now(lambda c:c.execute("INSERT INTO account_health(account_id,state,api_status,checked_at) VALUES ('plus-1','api_mismatch',401,?)",(at-600,)))
        async def probe(*args):return result
        monkeypatch.setattr(mirror,'probe',probe)
        await public_health.probe_once(db,'plus-1',on_cadence=False)
        assert db.read_now(br.held_out_on)=={'plus-1'}
        async def recovered(*args):return OK
        monkeypatch.setattr(mirror,'probe',recovered)
        await public_health.probe_once(db,'plus-1',on_cadence=False)
        assert db.read_now(br.held_out_on)==set()

async def test_new_api401_is_held_without_classifying_403_as_dead(db,at,monkeypatch):
    with clock.frozen(at):
        add_account(db,'plus-1',at=at)
        async def forbidden(*args):return dict(OK,api=403)
        monkeypatch.setattr(mirror,'probe',forbidden)
        await public_health.probe_once(db,'plus-1')
        assert health_row(db,'plus-1')['state']=='api_mismatch'
        assert db.read_now(br.held_out_on)==set()
        async def unauthorized(*args):return dict(OK,api=401)
        monkeypatch.setattr(mirror,'probe',unauthorized)
        await public_health.probe_once(db,'plus-1')
        assert health_row(db,'plus-1')['state']=='session_dead'
        assert db.read_now(br.held_out_on)=={'plus-1'}
