"""Migration, transaction rollback and mounted route regressions for commerce."""
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app  # Initialize the application's existing route import order.
from gateway import onboarding_commerce as routes, usage_details, admin_usage
from utils import onboarding_commerce as commerce, experience_tasks as tasks, store
from test_experience_tasks import attempt, started, NOW


def test_submission_and_delivery_event_times_roll_back_with_their_business_writes(attempt):
    tasks.attach_attempt('attempt', **attempt)
    lease = tasks.acquire_lease('attempt', owner='unit', now=NOW, ttl=1000)
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER deny_submission BEFORE UPDATE OF submission_count ON experience_tasks BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(store.StoreError):
        tasks.record_submission('attempt', lease, now=NOW+1)
    with store._connect() as conn:
        assert conn.execute('SELECT submission_count,submitted_at FROM experience_tasks').fetchone() == (0,None)
        conn.execute('DROP TRIGGER deny_submission')
    assert tasks.record_submission('attempt', lease, now=NOW+2)
    assert tasks.observe('attempt', lease, status='completed', now=NOW+3)
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER deny_delivery BEFORE UPDATE OF delivered_at ON experience_tasks BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(store.StoreError):
        tasks.finish_delivery('attempt', complete=True, now=NOW+4)
    with store._connect() as conn:
        assert conn.execute('SELECT settlement,delivered_at FROM experience_tasks').fetchone() == ('reserved',None)
        assert conn.execute('SELECT used FROM trial_grants').fetchone()[0] == 0
        conn.execute('DROP TRIGGER deny_delivery')
    assert tasks.finish_delivery('attempt', complete=True, now=NOW+5)
    with store._connect() as conn:
        assert conn.execute('SELECT submitted_at,delivered_at FROM experience_tasks').fetchone() == (NOW+2,NOW+5)


def test_legacy_missing_first_event_is_not_replaced_by_a_later_known_event(attempt):
    lease = started(attempt)
    tasks.observe('attempt', lease, status='completed', now=NOW+1)
    tasks.finish_delivery('attempt', complete=True, now=NOW+2)
    with store._connect() as conn:
        conn.execute('UPDATE trial_grants SET used=2')  # One older quota-only success, no event timestamp.
    value = commerce.funnel(since=NOW, until=NOW+100)
    assert value['unknown_history'] is True
    assert value['counts']['trial_started'] == value['counts']['trial_succeeded'] == 0


def test_migrate_legacy_execution_keeps_event_times_unknown():
    with sqlite3.connect(':memory:') as conn:
        tasks.migrate(conn)
        conn.execute('ALTER TABLE experience_tasks DROP COLUMN submitted_at')
        conn.execute('ALTER TABLE experience_tasks DROP COLUMN delivered_at')
        conn.execute("""INSERT INTO experience_tasks(attempt_id,email,seed,account_id,reservation_id,
            kind,phase,settlement,submission_count,created_at,updated_at,last_progress_at)
            VALUES ('legacy','old@example.test','s','a','r','chat','delivered','settled',1,10,20,20)""")
        tasks.migrate(conn)
        assert conn.execute('SELECT submitted_at,delivered_at FROM experience_tasks').fetchone() == (None,None)


def test_funnel_reads_without_mutating_any_source_and_reports_real_database_failure(attempt, monkeypatch):
    started(attempt)
    with store._connect() as conn:
        before = list(conn.iterdump())
    assert commerce.funnel(since=0, until=NOW+10)['unknown_history'] is False
    with store._connect() as conn:
        assert list(conn.iterdump()) == before
    real = store._connect
    def deny():
        conn = real()
        conn.set_authorizer(lambda action, table, *args:
                            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table=='experience_tasks'
                            else sqlite3.SQLITE_OK)
        return conn
    monkeypatch.setattr(store, '_connect', deny)
    with pytest.raises(store.StoreError):
        commerce.funnel(since=0, until=NOW+10)


def test_route_migration_has_one_owner_and_keeps_the_admin_gate(db):
    api = FastAPI()
    for router in (usage_details.router, admin_usage.router, routes.router):
        api.include_router(router)
    for path in ('/api/orders','/wallet/export.csv','/admin/api/orders/export.csv','/admin/api/funnel'):
        assert sum(route.path==path for route in api.routes) == 1
    with TestClient(api) as client:
        assert client.get('/admin/api/funnel').status_code == 401
        response = client.get('/admin/api/funnel?since=100&until=10',headers={'cookie':'admin_auth=test-admin-password'})
        assert response.status_code == 400


@pytest.mark.parametrize('query',[{'status':'invalid'},{'since':'-1'},{'since':'10','until':'9'},
                                  {'since':'invalid'},{'order_id':'x'*513}])
def test_order_filter_contract_rejects_invalid_values(query):
    with pytest.raises(ValueError):
        commerce.OrderFilters.from_query(query)
