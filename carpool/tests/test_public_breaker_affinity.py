"""T1 breaker + health gate and T2 affinity/switch reasons, through real SQLite and ASGI.

Scenarios are taken from the reviewed user feedback:
* FB-1BB6: a Plus account whose latest probe said session_dead kept receiving
  new leases (..7c0692 got 532 leases after being marked dead).
* FB-8415: one Pro account answering core 401 from many seats for ~27 minutes.
* FB-3759 / FB-70E1 / FB-81BB: returning visitors placed on other accounts.
"""
import pytest
from carpool.errors import SoldOut
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import clock
from carpool import public_benefit as pb
from carpool import public_breaker as br
from tests.conftest import add_public_account as add_account


@pytest.fixture(autouse=True)
def gate_on(monkeypatch):
    """These tests exercise the gate; production starts with the default ``off``.
    Tests that need another mode set it themselves.

    P0.4: the public health loop defaults to on; the switch is tested elsewhere.
    """
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')


def visitor(db, at):
    return db.write_now(lambda c: pb.create_visitor_on(c, at))


def acquire(db, token, at, tier='plus', account=''):
    return db.write_now(lambda c: pb.acquire_on(c, token, tier, at, account_id=account, queue_enabled=False))


def used(db, token, at, account, content, tier='plus'):
    lease = acquire(db, token, at, tier, account)
    db.write_now(lambda c: pb.claim_on(c, account, lease.seat, content, lease.binding_id, at))
    db.write_now(lambda c: pb.release_on(c, token, lease.lease_id, at))
    return lease


def set_health(db, account, state, at):
    db.write_now(lambda c: c.execute(
        "INSERT INTO account_health(account_id,state,checked_at,next_due_at) VALUES (?,?,?,?) "
        "ON CONFLICT(account_id) DO UPDATE SET state=excluded.state,checked_at=excluded.checked_at",
        (account, state, at, at + 7200)))


# ---------------------------------------------------------------- T1 health gate

def test_known_dead_account_gets_no_new_leases_and_stale_health_is_not_offered(db, at):
    with clock.frozen(at):
        add_account(db, 'plus-dead', at=at)
        add_account(db, 'plus-live', at=at)
        set_health(db, 'plus-dead', 'session_dead', at)
        # Stale-but-ok health (probes stopped 56h ago, the measured production
        # state) is not evidence that the account is alive. Until it is probed
        # again it must not be offered for a new seat.
        set_health(db, 'plus-live', 'ok', at - 56 * 3600)
        with pytest.raises(SoldOut):
            acquire(db, visitor(db, at), at)
        set_health(db, 'plus-live', 'ok', at)
        for _ in range(pb.SEATS_PER_ACCOUNT):
            assert acquire(db, visitor(db, at), at).account_id == 'plus-live'
        with pytest.raises(SoldOut):
            acquire(db, visitor(db, at), at)  # live is full; dead is never offered
        assert db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) FROM pb_leases WHERE account_id='plus-dead'").fetchone()[0]) == 0


def test_capacity_excludes_held_out_accounts(db, at):
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        add_account(db, 'plus-b', at=at)
        assert db.read_now(pb.capacity_on)['plus']['total'] == 2 * pb.SEATS_PER_ACCOUNT
        set_health(db, 'plus-b', 'anonymous_credential', at)
        assert db.read_now(pb.capacity_on)['plus'] == {
            'total': pb.SEATS_PER_ACCOUNT, 'free': pb.SEATS_PER_ACCOUNT}


# ---------------------------------------------------------------- T1 breaker state machine

def test_core_401_from_one_seat_never_trips(db, at):
    add_account(db, 'pro-1', tier='pro', at=at)
    for n in range(20):
        assert db.write_now(lambda c: br.signal_on(c, 'pro-1', 'core_401', 'pb-1', at + n, current_mode='enforce')) == ''


def test_core_401_from_two_seats_trips_and_anonymous_needs_two(db, at):
    add_account(db, 'pro-1', tier='pro', at=at)
    states = [db.write_now(lambda c: br.signal_on(c, 'pro-1', 'core_401', 'pb-%d' % (n % 2), at + n,
                                                  current_mode='enforce')) for n in range(5)]
    assert states == ['', '', '', '', 'suspect']
    # Back to two (2026-11-03): the one-signal decision rested on data that could not
    # show false positives; it returns to the user once the criterion is validated.
    add_account(db, 'plus-1', at=at)
    assert db.write_now(lambda c: br.signal_on(c, 'plus-1', 'anonymous_document', 'pb-3', at, current_mode='enforce')) == ''
    assert db.write_now(lambda c: br.signal_on(c, 'plus-1', 'anonymous_document', 'pb-4', at + 30, current_mode='enforce')) == 'suspect'
    # Outside the window does not count.
    add_account(db, 'plus-2', at=at)
    db.write_now(lambda c: br.signal_on(c, 'plus-2', 'anonymous_document', 'pb-5', at, current_mode='enforce'))
    assert db.write_now(lambda c: br.signal_on(c, 'plus-2', 'anonymous_document', 'pb-6', at + br.ANON_WINDOW + 1,
                                               current_mode='enforce')) == ''


def _trip(db, account, at):
    for n in range(br.ANON_THRESHOLD):
        state = db.write_now(lambda c: br.signal_on(c, account, 'anonymous_document', 'pb-%d' % n, at + n,
                                                    current_mode='enforce'))
    return state


def test_anonymous_signals_then_dead_probe_marks_dead_and_holds_out(db, at):
    """Signals -> suspect -> confirming probe says dead -> dead. Never dead without the probe."""
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        assert _trip(db, 'plus-1', at) == 'suspect'
        assert db.read_now(lambda c: c.execute('SELECT state FROM pb_account_breaker').fetchone()[0]) == 'suspect'
        with pytest.raises(SoldOut):
            acquire(db, visitor(db, at), at)
        assert db.write_now(lambda c: br.probe_result_on(c, 'plus-1', 'session_dead', at + 30)) == 'dead'
        with pytest.raises(SoldOut):
            acquire(db, visitor(db, at), at)
        actions = db.read_now(lambda c: [r[0] for r in c.execute(
            "SELECT action FROM audit_events WHERE target='plus-1' ORDER BY id")])
        assert actions == ['pool.breaker.suspect', 'pool.breaker.dead']


def test_anonymous_signals_then_ok_probe_clears_and_admits_again(db, at):
    """Signals -> suspect -> confirming probe says ok -> cleared; a misfire costs one probe."""
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        assert _trip(db, 'plus-1', at) == 'suspect'
        with pytest.raises(SoldOut):
            acquire(db, visitor(db, at), at)
        assert db.write_now(lambda c: br.probe_result_on(c, 'plus-1', 'ok', at + 30)) == ''
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_breaker_signals').fetchone()[0]) == 0
        assert acquire(db, visitor(db, at), at).account_id == 'plus-1'
        actions = db.read_now(lambda c: [r[0] for r in c.execute(
            "SELECT action FROM audit_events WHERE target='plus-1' ORDER BY id")])
        assert actions == ['pool.breaker.suspect', 'pool.breaker.cleared']


def test_signed_in_page_with_plan_asked_without_bearer_is_inconclusive_not_dead():
    """Acceptance 2026-11-03, healthy Plus ..1f87a9: page signed in, /me 200, plan check 200
    with no plan because it was asked without a bearer -> recorded session_dead, which the
    health gate then held out. Without a bearer the plan answer proves nothing."""
    from carpool import health
    probe = {'page': 200, 'api': 200, 'signed_in': True, 'identity_verified': False,
             'plan_status': 200, 'plan_type': '', 'bearer': False}
    assert health.classify(probe)[0] == 'probe_failed'
    assert health.classify(dict(probe, bearer=True))[0] == 'session_dead'
    # Signed-out page stays dead with or without a bearer.
    assert health.classify(dict(probe, signed_in=False))[0] == 'session_dead'
    # A mirror older than the bearer probe reports no field and never sends a bearer:
    # same case, inconclusive (review F4a: new site + old mirror judged healthy Plus dead).
    no_field = dict(probe)
    no_field.pop('bearer')
    assert health.classify(no_field)[0] == 'probe_failed'
    assert health.classify(dict(no_field, signed_in=False))[0] == 'session_dead'
    assert health.classify(dict(probe, bearer=True, identity_verified=True, plan_type='plus'))[0] == 'ok'


async def test_free_accounts_are_never_tripped_but_are_probed(db, at, monkeypatch):
    """Free pages are often anonymous by design (..247735/..3b5625 kept sending fine),
    so the passive breaker still leaves Free alone. Health probing is a separate
    judgement: the directory offers Free accounts, so they are probed like paid ones."""
    from carpool import mirror, public_health
    probed = []

    async def fake_probe(account_id, where=''):
        probed.append(account_id)
        if account_id.startswith('free'):
            return {'page': 200, 'api': 200, 'signed_in': True, 'identity_verified': False,
                    'identity_state': 'verified', 'tier_state': 'not_paid', 'bearer': True,
                    'plan_type': 'free', 'plan_status': 200, 'exit_ip': ''}
        return {'page': 200, 'api': 200, 'signed_in': True, 'identity_verified': True,
                'plan_type': 'plus', 'plan_status': 200, 'bearer': True, 'exit_ip': ''}
    monkeypatch.setattr(mirror, 'probe', fake_probe)
    with clock.frozen(at):
        add_account(db, 'free-1', tier='free', purpose='free', at=at)
        add_account(db, 'plus-1', at=at)
        for n in range(3):
            assert db.write_now(lambda c: br.signal_on(c, 'free-1', 'anonymous_document', 'pb-1', at + n,
                                                       current_mode='enforce')) == ''
        for n in range(6):
            assert db.write_now(lambda c: br.signal_on(c, 'free-1', 'core_401', 'pb-%d' % (n % 2), at + n,
                                                       current_mode='enforce')) == ''
        assert db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) FROM pb_breaker_signals WHERE account_id='free-1'").fetchone()[0]) == 0
        # Nothing has been probed yet: due_on must pick both tiers.
        db.write_now(lambda c: c.execute(
            "DELETE FROM account_health WHERE account_id IN ('free-1','plus-1')"))
        await public_health.tick(db, set())
        assert 'free-1' in probed and 'plus-1' in probed
        assert db.read_now(lambda c: c.execute(
            "SELECT state FROM account_health WHERE account_id='free-1'").fetchone()[0]) == 'ok'
        assert acquire(db, visitor(db, at), at, 'free').account_id == 'free-1'


def test_suspect_blocks_admission_then_ok_probe_clears(db, at):
    with clock.frozen(at):
        add_account(db, 'pro-1', tier='pro', at=at)
        for n in range(5):
            db.write_now(lambda c: br.signal_on(c, 'pro-1', 'core_401', 'pb-%d' % (n % 2), at, current_mode='enforce'))
        with pytest.raises(SoldOut):
            acquire(db, visitor(db, at), at, 'pro')
        assert db.read_now(lambda c: br.unavailable_tiers_on(c, set())) == ['pro']
        assert db.write_now(lambda c: br.probe_result_on(c, 'pro-1', 'ok', at + 60)) == ''
        assert acquire(db, visitor(db, at), at, 'pro').account_id == 'pro-1'
        actions = db.read_now(lambda c: [r[0] for r in c.execute(
            "SELECT action FROM audit_events WHERE target='pro-1' ORDER BY id")])
        assert actions == ['pool.breaker.suspect', 'pool.breaker.cleared']


def test_dead_needs_two_consecutive_ok_probes_and_inconclusive_resets(db, at):
    add_account(db, 'plus-1', at=at)
    for n in range(2):
        db.write_now(lambda c: br.signal_on(c, 'plus-1', 'anonymous_document', 's%d' % n, at, current_mode='enforce'))
    assert db.write_now(lambda c: br.probe_result_on(c, 'plus-1', 'session_dead', at + 1)) == 'dead'
    assert db.write_now(lambda c: br.probe_result_on(c, 'plus-1', 'ok', at + 2)) == 'dead'
    assert db.write_now(lambda c: br.probe_result_on(c, 'plus-1', 'soft_limited', at + 3)) == 'dead'
    assert db.write_now(lambda c: br.probe_result_on(c, 'plus-1', 'ok', at + 4)) == 'dead'
    assert db.write_now(lambda c: br.probe_result_on(c, 'plus-1', 'ok', at + 5)) == ''


def test_shadow_mode_records_and_audits_but_never_blocks(db, at):
    with clock.frozen(at):
        add_account(db, 'pro-1', tier='pro', at=at)
        for n in range(5):
            db.write_now(lambda c: br.signal_on(c, 'pro-1', 'core_401', 'pb-%d' % (n % 2), at, current_mode='shadow'))
        row = db.read_now(lambda c: dict(c.execute('SELECT state,shadow FROM pb_account_breaker').fetchone()))
        assert row == {'state': 'suspect', 'shadow': 1}
        assert acquire(db, visitor(db, at), at, 'pro').account_id == 'pro-1'
        assert db.read_now(lambda c: c.execute(
            "SELECT detail FROM audit_events WHERE action='pool.breaker.suspect'").fetchone()[0]).startswith('shadow ')


def test_off_mode_and_unknown_account_are_ignored(db, at):
    add_account(db, 'pro-1', tier='pro', at=at)
    assert db.write_now(lambda c: br.signal_on(c, 'pro-1', 'core_401', 'a', at, current_mode='off')) == ''
    assert db.write_now(lambda c: br.signal_on(c, 'ghost', 'core_401', 'a', at, current_mode='enforce')) == ''
    assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_breaker_signals').fetchone()[0]) == 0


def test_seated_visitor_is_told_account_unavailable(db, at):
    """Existing seats are not cut; their 15 s activity check carries the notice."""
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        who = visitor(db, at)
        lease = acquire(db, who, at)
        ticket = db.write_now(lambda c: pb.issue_on(c, who, lease.lease_id, at))
        grant = db.write_now(lambda c: pb.consume_on(c, ticket, at))
        args = (grant.grant_id or ticket, lease.account_id, lease.seat, lease.binding_id, at)
        assert 'account_unavailable' not in db.write_now(lambda c: pb.activity_on(c, *args))
        set_health(db, 'plus-1', 'session_dead', at)
        assert db.write_now(lambda c: pb.activity_on(c, *args))['account_unavailable'] is True


# ---------------------------------------------------------------- internal endpoints

async def test_breaker_signal_endpoint_requires_internal_key_and_validates(db, at, monkeypatch):
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'enforce')
    add_account(db, 'pro-1', tier='pro', at=at)
    app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as c:
        body = {'account_id': 'pro-1', 'kind': 'core_401', 'seat': 'pb-1'}
        assert (await c.post('/internal/breaker/signal', json=body)).status_code in (401, 403, 404)
        k = {'x-carpool-key': 'synthetic-key'}
        assert (await c.post('/internal/breaker/signal', headers=k, json={**body, 'kind': 'bogus'})).status_code == 422
        with clock.frozen(at):
            for n in range(5):
                r = await c.post('/internal/breaker/signal', headers=k, json={**body, 'seat': 'pb-%d' % (n % 2)})
        assert r.json() == {'state': 'suspect', 'mode': 'enforce'}
        state = (await c.get('/internal/breaker/state', headers=k, params={'account_id': 'pro-1'})).json()
        assert state == {'state': 'suspect', 'shadow': False, 'unhealthy': False, 'mode': 'enforce'}


async def test_home_omits_accounts_with_unhealthy_credentials(db, at, monkeypatch):
    monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'enforce')
    with clock.frozen(at):
        add_account(db, 'pro-1', tier='pro', at=at)
        add_account(db, 'plus-1', at=at)
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as c:
            page = (await c.get('/')).text
            assert page.count('class="account-row"') == 2
            set_health(db, 'pro-1', 'session_dead', at)
            page = (await c.get('/')).text
            assert page.count('class="account-row"') == 1
            assert page.count('<span class="account-state">可进入</span>') == 1
            set_health(db, 'plus-1', 'session_dead', at)
            page = (await c.get('/')).text
            # Plus itself unavailable: do not suggest using Plus.
            assert 'class="account-row"' not in page


# ---------------------------------------------------------------- T2 reasons

def test_switch_reason_codes(db, at):
    with clock.frozen(at):
        add_account(db, 'a-home', at=at)
        add_account(db, 'b-other', at=at)
        who = visitor(db, at)
        used(db, who, at, 'a-home', 'conv-home')
        # 1) Home full -> 'full'
        fillers = [acquire(db, visitor(db, at), at + 1, account='a-home')
                   for _ in range(pb.SEATS_PER_ACCOUNT)]
        lease = acquire(db, who, at + 2)
        assert (lease.account_id, lease.switched) == ('b-other', 'full')
        db.write_now(lambda c: pb.release_on(c, who, lease.lease_id, at + 2))
        for f in fillers:
            db.write_now(lambda c: c.execute('UPDATE pb_leases SET released_at=? WHERE lease_id=?', (at + 3, f.lease_id)))
        # 2) Home unhealthy -> 'breaker' (held out by health)
        set_health(db, 'a-home', 'session_dead', at + 3)
        lease = acquire(db, who, at + 4)
        assert (lease.account_id, lease.switched) == ('b-other', 'breaker')
        db.write_now(lambda c: pb.release_on(c, who, lease.lease_id, at + 4))
        # 3) Home healthy and free -> back home, not switched
        set_health(db, 'a-home', 'ok', at + 5)
        lease = acquire(db, who, at + 6)
        assert (lease.account_id, lease.switched) == ('a-home', '')
        reasons = db.read_now(lambda c: [r[0] for r in c.execute('SELECT reason FROM pb_affinity_misses ORDER BY id')])
        assert reasons == ['full', 'breaker']


def test_first_time_visitor_has_no_switch_reason(db, at):
    with clock.frozen(at):
        add_account(db, 'a', at=at)
        lease = acquire(db, visitor(db, at), at)
        assert lease.switched == ''
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_affinity_misses').fetchone()[0]) == 0


async def test_explicit_unhealthy_account_never_switches_to_another_account(db, at):
    h = {'origin': 'https://public.test'}
    with clock.frozen(at):
        add_account(db, 'a-home', at=at)
        add_account(db, 'b-other', at=at)
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as c:
            assert (await c.post('/identity', headers=h)).status_code == 204
            await c.get('/')
            first = await c.post('/enter/account/1', headers=h)
            assert first.status_code == 303, first.text
            assert first.headers['location'].startswith('https://mirror.test/enter?t=')
            assert 'switched=1' not in first.headers['location']
            token = c.cookies[pb.COOKIE]
            lease = db.read_now(lambda conn: dict(conn.execute('SELECT * FROM pb_leases').fetchone()))
            db.write_now(lambda conn: pb.claim_on(conn, lease['account_id'], 'pb-%d' % lease['owner_id'], 'conv-x',
                                                  'b-%d' % lease['owner_id'], at))
            db.write_now(lambda conn: pb.release_on(conn, token, lease['lease_id'], at))
            set_health(db, lease['account_id'], 'session_dead', at)
            second = await c.post('/enter/account/1', headers=h)
            assert second.status_code == 403 and '暂不可用' in second.text
            assert 'location' not in second.headers
            assert db.read_now(lambda conn:conn.execute('SELECT count(*) FROM pb_leases WHERE released_at IS NULL').fetchone()[0]) == 0


def test_off_mode_only_disables_passive_breaker_not_authentication_gate(db, at, monkeypatch):
    """Passive breaker configuration cannot admit a confirmed invalid credential."""
    with clock.frozen(at):
        add_account(db, 'plus-dead', at=at)
        set_health(db, 'plus-dead', 'session_dead', at)
        monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'off')
        assert db.read_now(lambda c: br.held_out_on(c)) == {'plus-dead'}
        with pytest.raises(SoldOut):
            acquire(db, visitor(db, at), at)
        monkeypatch.setenv('CARPOOL_BREAKER_MODE', 'shadow')
        assert db.read_now(lambda c: br.held_out_on(c)) == {'plus-dead'}


async def test_public_health_probes_mirror_over_compose_network_not_public_ingress(db, at, monkeypatch):
    """Measured 2026-11-03: both public ingresses return 404 for /internal/*,
    so a probe sent to the public mirror origin always failed ('镜像不可达')."""
    from carpool import mirror, public_health
    seen = []

    async def fake_probe(account_id, where=''):
        seen.append(where)
        return {'page': 200, 'api': 200, 'signed_in': True, 'exit_ip': ''}
    monkeypatch.setattr(mirror, 'probe', fake_probe)
    with clock.frozen(at):
        add_account(db, 'plus-1', at=at)
        state = await public_health.probe_once(db, 'plus-1')
    assert state == 'ok'
    assert seen == [public_health.PUBLIC_MIRROR_INTERNAL]


@pytest.mark.parametrize('api,excluded', [(401,True),(403,False),(429,False),(500,False)])
def test_api_401_gate_precedes_affinity_with_breaker_off(db,at,monkeypatch,api,excluded):
    monkeypatch.setenv('CARPOOL_BREAKER_MODE','off')
    with clock.frozen(at):
        add_account(db,'plus-home',at=at);add_account(db,'plus-other',at=at)
        token=visitor(db,at)
        used(db,token,at,'plus-home','conversation-home')
        db.write_now(lambda c:c.execute(
            "INSERT INTO account_health(account_id,state,api_status,checked_at,next_due_at) "
            "VALUES ('plus-home','api_mismatch',?,?,?) "
            "ON CONFLICT(account_id) DO UPDATE SET state=excluded.state,"
            "api_status=excluded.api_status,checked_at=excluded.checked_at,"
            "next_due_at=excluded.next_due_at",(api,at-600,at+7200)))
        assert ('plus-home' in db.read_now(br.held_out_on))==excluded
        lease=acquire(db,token,at)
        assert lease.account_id==('plus-other' if excluded else 'plus-home')
        if excluded:assert 'plus-home' in db.read_now(lambda c:br.recheck_due_on(c,at))
        db.write_now(lambda c:pb.release_on(c,token,lease.lease_id,at))
        set_health(db,'plus-home','ok',at)
        assert acquire(db,token,at,account='plus-home').account_id=='plus-home'
