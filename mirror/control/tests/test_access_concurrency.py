"""Concurrency proofs at the transactional grant boundary (not browser E2E)."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from mirror_control import access, clock
from mirror_control import public_benefit as runtime
from mirror_control.errors import Denied

from tests.conftest import add_account


def test_twenty_creators_and_redeemers_share_one_grant(db, at):
    with clock.frozen(at):
        add_account(db)
        barrier = Barrier(20)

        def create(_):
            barrier.wait(timeout=10)
            try:
                return db.write_now(lambda c: access.create_on(
                    c, 'client', 'subject', 'plus', at + 60,
                    'concurrent-request-0001', at))['grant_id']
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=20) as pool:
            ids = list(pool.map(create, range(20)))
        assert len(set(ids)) == 1
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0]) == 1
        ticket = db.write_now(lambda c: access.ticket_on(c, 'client', ids[0], at))
        barrier = Barrier(20)

        def redeem(_):
            barrier.wait(timeout=10)
            try:
                db.write_now(lambda c: runtime.consume_on(c, ticket, at))
                return True
            except Denied:
                return False
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=20) as pool:
            assert sum(pool.map(redeem, range(20))) == 1


def test_twenty_tasks_compete_for_last_execution_capacity(db, at):
    from mirror_control.errors import SoldOut
    with clock.frozen(at):
        add_account(db)
        limit = runtime.DEFAULT_ACCOUNT_LIMIT
        grant = db.write_now(lambda c: access.create_on(
            c, 'client', 'subject', 'plus', at + 60, 'execution-capacity-test', at))
        ticket = db.write_now(lambda c: access.ticket_on(c, 'client', grant['grant_id'], at))
        who = db.write_now(lambda c: runtime.consume_on(c, ticket, at))
        def admit(task):
            return db.write_now(lambda c: runtime.admit_task_on(
                c, ticket, who.account_id, who.seat, who.binding_id,
                task, 'chat', at, account_limit=limit))
        for i in range(limit - 1):
            admit(f'prefill-{i}')
        barrier = Barrier(20)
        def contend(i):
            barrier.wait(timeout=10)
            try:
                admit(f'contender-{i}')
                return True
            except SoldOut:
                return False
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=20) as pool:
            assert sum(pool.map(contend, range(20))) == 1
        assert db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) FROM pb_tasks WHERE state='running'"
        ).fetchone()[0]) == limit
        db.write_now(lambda c: runtime.finish_task_on(
            c, grant['grant_id'], 'prefill-0', 'failed', at))
        assert admit('after-failure') == grant['grant_id']
