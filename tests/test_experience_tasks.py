"""Local transaction and input boundaries supplement the independent contract."""
import pytest

from utils import experience_tasks as tasks, store, trials

NOW = 1800000000


@pytest.fixture
def attempt(db):
    store.create_user_with_trial('owner@example.test', password_hash='synthetic', seed='owner',
                                 status='active', trial_tier='plus', trial_total=3)
    store.upsert_account('credential', plan_type='plus', status='healthy')
    store.upsert_user('owner', current_account='credential', plan_type='plus', status='trial')
    reservation = trials.reserve('owner')
    arguments = dict(email='owner@example.test', seed='owner',
                     account_id=store.get_account('credential')['account_id'],
                     reservation_id=reservation, kind='chat', now=NOW)
    return arguments


def started(arguments):
    tasks.attach_attempt('attempt', **arguments)
    lease = tasks.acquire_lease('attempt', owner='scheduler', now=NOW, ttl=1000)
    assert tasks.record_submission('attempt', lease, now=NOW)
    return lease


def test_attachment_and_pid_ownership_transfer_roll_back_together(attempt):
    with store._connect() as connection:
        before = connection.execute('SELECT instance_id FROM trial_reservations').fetchone()[0]
        connection.execute("""CREATE TRIGGER fail_attach BEFORE UPDATE ON trial_reservations
            BEGIN SELECT RAISE(ABORT,'injected'); END""")
    with pytest.raises(store.StoreError):
        tasks.attach_attempt('attempt', **attempt)
    assert tasks.get_task('attempt') is None
    with store._connect() as connection:
        assert connection.execute('SELECT instance_id FROM trial_reservations').fetchone()[0] == before


def test_reattachment_cannot_change_the_original_execution_identity(attempt):
    tasks.attach_attempt('attempt', **attempt)
    with pytest.raises(ValueError):
        tasks.attach_attempt('attempt', **{**attempt, 'account_id':'another-account'})
    assert tasks.get_task('attempt').account_id == attempt['account_id']


def test_no_success_without_submission_even_with_a_fabricated_result(attempt):
    tasks.attach_attempt('attempt', **attempt)
    lease = tasks.acquire_lease('attempt', owner='scheduler', now=NOW)
    assert not tasks.observe('attempt', lease, status='completed', result_body='text', now=NOW)
    assert not tasks.finish_delivery('attempt', complete=True, now=NOW)
    assert store.get_trial_grant(attempt['email'])['used'] == 0


@pytest.mark.parametrize('bad', ['true', 1, None])
def test_delivery_evidence_must_be_an_actual_boolean(attempt, bad):
    started(attempt)
    with pytest.raises(ValueError):
        tasks.finish_delivery('attempt', complete=bad, now=NOW)


def test_trusted_complete_transport_can_settle_without_an_archival_copy(attempt):
    lease = started(attempt)
    assert tasks.observe('attempt', lease, status='completed', now=NOW + 1)
    assert tasks.get_task('attempt').result_body is None
    assert tasks.finish_delivery('attempt', complete=True, now=NOW + 2)
    tasks.fail('attempt', lease, reason='archive_failed', execution_ended=True, now=NOW + 3)
    assert store.get_trial_grant(attempt['email'])['used'] == 1
    assert tasks.get_task('attempt').settlement == 'settled'


def test_execution_ids_cannot_be_replaced_by_later_observations(attempt):
    lease = started(attempt)
    tasks.observe('attempt', lease, status='running', upstream_task_id='original', now=NOW + 1)
    with pytest.raises(ValueError):
        tasks.observe('attempt', lease, status='running', upstream_task_id='different', now=NOW + 2)
    assert tasks.get_task('attempt').upstream_task_id == 'original'


def test_stale_observation_cannot_restart_an_unknown_fault_window(attempt):
    lease = started(attempt)
    tasks.observe('attempt', lease, status='unknown', now=NOW + 100)
    assert not tasks.observe('attempt', lease, status='running', now=NOW + 99)
    assert tasks.get_task('attempt').unknown_since == NOW + 100


def test_expired_lease_cannot_mark_execution_ended(attempt):
    lease = started(attempt)
    assert not tasks.fail('attempt', lease, reason='timeout', execution_ended=True, now=NOW + 1000)
    assert tasks.get_task('attempt').depends_on_account
    assert tasks.get_task('attempt').settlement == 'reserved'
