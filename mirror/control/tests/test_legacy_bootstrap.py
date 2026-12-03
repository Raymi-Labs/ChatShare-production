import sqlite3

import pytest
from mirror_control.db import Db
from mirror_control.legacy_bootstrap import migrate

from tests.conftest import add_account


def fixture(tmp_path):
    inventory=Db(tmp_path/'inventory');inventory.migrate()
    for i in range(5):add_account(inventory,'a'+str(i),purpose='off')
    source=tmp_path/'legacy';c=sqlite3.connect(source)
    c.executescript('''CREATE TABLE orders(user_id,paid_at,amount_minor);
    CREATE TABLE entitlements(entitlement_id,user_id,tier,state,ends_at,retained_until,seats);
    CREATE TABLE seat_bindings(id,entitlement_id,state,account_id,seat);
    CREATE TABLE conversations(user_id,account_id,conv_id,binding_id,seat,mode,created_at);''')
    for i in range(5):
        c.execute('INSERT INTO orders VALUES (?,?,?)',('u'+str(i),1,3100))
        c.execute('INSERT INTO entitlements VALUES (?,?,?,?,?,?,?)',('e'+str(i),'u'+str(i),'plus','active' if i<4 else 'revoked',2000,2300,5))
        c.execute('INSERT INTO seat_bindings VALUES (?,?,?,?,?)',(i,'e'+str(i),'active','a'+str(i),'seat-1'))
    c.execute("INSERT INTO conversations VALUES ('u0','a0','owned','b-0','seat-1','writable',1)")
    c.execute("INSERT INTO conversations VALUES ('u0','a0','wrong-seat','b-0','seat-2','writable',1)")
    c.commit();c.close();return source,inventory


def test_dry_run_and_transfer(tmp_path,db):
    source,inventory=fixture(tmp_path)
    try:
        r,m=migrate(db,source,inventory.path,'commercial',at=100)
        assert r==dict(users=5,accounts=5,grants=4,history_verified=1,history_quarantined=1,applied=False)
        assert db.read_now(lambda c:c.execute('SELECT count(*) FROM accounts').fetchone()[0])==0
        r,m=migrate(db,source,inventory.path,'commercial',at=100,apply=True)
        assert len(m)==4 and all(x['handoff_verified'] for x in m.values())
        assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_content').fetchone()[0])==1
        assert inventory.read_now(lambda c:c.execute("SELECT count(*) FROM accounts WHERE purpose='off'").fetchone()[0])==5
        with pytest.raises(ValueError,match='empty'):migrate(db,source,inventory.path,'commercial',at=100,apply=True)
    finally:inventory.close()


def test_dual_allocation_rejected_atomically(tmp_path,db):
    source,inventory=fixture(tmp_path)
    try:
        inventory.write_now(lambda c:c.execute("UPDATE accounts SET purpose='paid' WHERE account_id='a4'"))
        with pytest.raises(ValueError,match='drained'):migrate(db,source,inventory.path,'commercial',at=100,apply=True)
        assert db.read_now(lambda c:c.execute('SELECT count(*) FROM accounts').fetchone()[0])==0
    finally:inventory.close()
