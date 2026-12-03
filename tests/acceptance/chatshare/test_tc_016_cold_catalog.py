"""TC016: a pre-catalog Seat remains usable inside migration transactions.

Build the actual legacy rows without prewarming catalog APIs. SQLite's busy
wait is shortened only to keep the incorrect nested-writer failure bounded.
"""
import pytest
from utils import configs, store, entitlement_store, seat_store

NOW=1800000000
EMAIL='cold-seat@example.test'
EID='cold-formal-seat'
OID='legacy-paid-order'

@pytest.fixture
def cold_seat(db,monkeypatch):
    monkeypatch.setattr(configs,'max_shared_seeds_per_account',3)
    monkeypatch.setattr(store.time,'time',lambda:NOW)
    store.create_user_with_trial(EMAIL,password_hash='synthetic',seed='cold-owner',status='active',
                                 trial_tier='plus',trial_total=3)
    store.upsert_account('cold-credential',plan_type='plus',status='healthy')
    uid=store.get_user_auth(EMAIL)['user_id'];aid=store.get_account('cold-credential')['account_id']
    with store._connect() as conn:
        conn.execute('INSERT INTO orders(order_id,email,tier_id,amount,status,expires_at,created_at,updated_at) '
                     'VALUES(?,?,?,?,?,?,?,?)',(OID,EMAIL,'plus-shared-1m','39','paid',NOW+86400,NOW-29*86400,NOW-60))
        conn.execute('INSERT INTO user_entitlements VALUES(?,?,?,?,?)',(EID,uid,'plus',aid,'adopted'))
        conn.execute('INSERT INTO entitlement_orders VALUES(?,?,?,?,0)',(OID,EID,EMAIL,'plus-shared-1m'))
        seat_store.bind(conn,EID,aid,OID,'shared')
        assert conn.execute("SELECT 1 FROM meta WHERE key='catalog.initialized.v1'").fetchone() is None
    real_connect=store._connect
    def bounded_connection():
        conn=real_connect();conn.execute('PRAGMA busy_timeout=80');return conn
    monkeypatch.setattr(store,'_connect',bounded_connection)
    return aid

@pytest.mark.parametrize('operation',['source_details','sources','retention','sync'])
def test_tc_016_cold_formal_seat_uses_callers_transaction(cold_seat,operation):
    with store._connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        if operation=='source_details':
            result=seat_store.source_details(conn,OID)
            assert result[0][0]=='plus' and result[0][2]==NOW+86400
        elif operation=='sources':
            assert seat_store.sources(conn,EID,EMAIL,'plus')==[(NOW+86400,OID)]
        elif operation=='retention':
            seat=seat_store.get(conn,EID)
            assert seat_store.reservation_source(conn,seat,EMAIL,'plus',NOW)==OID
        else:
            result=entitlement_store.sync_on_conn(conn,EMAIL,NOW)
            assert result['entitlements'][0]['entitlement_id']==EID
        conn.rollback()
    # Any additive catalog migration must be in the caller's atomic boundary.
    with store._connect() as conn:
        assert conn.execute("SELECT 1 FROM meta WHERE key='catalog.initialized.v1'").fetchone() is None
        assert conn.execute('SELECT amount,expires_at FROM orders WHERE order_id=?',(OID,)).fetchone()==('39',NOW+86400)
        assert seat_store.get(conn,EID).account_id==cold_seat
