import asyncio
import sqlite3

import pytest
from chatshare_site.db import Database
from chatshare_site.legacy_ledger import import_ledger


class Mirror:
    async def get_grant(self,gid):
        return dict(grant_id=gid,account_alias='original',tier='plus',pool_policy='shared_5',expires_at=1000,retain_until=1100,released_at=None)

def source(path):
    c=sqlite3.connect(path)
    c.executescript('''
    CREATE TABLE users(user_id,email,password_hash,verified_at,created_at,status,deleted_at,is_admin);
    CREATE TABLE orders(order_id,user_id,offer_id,entitlement_id,tier,seats,days,amount_minor,paid_at,created_at,provider_txn,refunded_minor,refunded_at);
    CREATE TABLE entitlements(entitlement_id,user_id,tier,seats,state,ends_at,retained_until,source_order_id);
    CREATE TABLE seat_bindings(id,entitlement_id,state,account_id);
    INSERT INTO users VALUES ('u','a@example.test','pbkdf2_sha256$test',10,5,'active',0,1);
    INSERT INTO orders VALUES ('purchase','u','plus-month','e','plus',5,30,3100,10,5,'txn1',100,20);
    INSERT INTO orders VALUES ('renew','u','plus-month','e','plus',5,30,3100,20,15,'txn2',0,0);
    INSERT INTO orders VALUES ('gift','u','pro-month','p','pro',5,30,0,20,15,'',0,0);
    INSERT INTO entitlements VALUES ('e','u','plus',5,'active',1000,1100,'purchase');
    INSERT INTO entitlements VALUES ('p','u','pro',5,'active',1000,1100,'gift');
    INSERT INTO entitlements VALUES ('revoked','u','plus',5,'revoked',1000,1100,'purchase');
    INSERT INTO entitlements VALUES ('expired','u','plus',5,'active',90,95,'purchase');
    INSERT INTO seat_bindings VALUES (1,'e','active','account');
    ''');c.commit();c.close()
    return path

def mapping():return {'e':dict(source_account_id='account',user_id='u',grant_id='g',account_alias='original',handoff_verified=True)}
def run(db,src,*,apply=False,grants=None):
    return asyncio.run(import_ledger(db,Mirror(),src,mapping() if grants is None else grants,at=100,actor='test',apply=apply))

def test_ledger_rehearsal_and_idempotency(tmp_path):
    src=source(tmp_path/'source');db=Database(tmp_path/'target')
    before=db.query("SELECT name FROM sqlite_master WHERE type='table'")
    assert run(db,src)['new_users']==1
    assert not db.query('SELECT * FROM users')
    assert db.query("SELECT name FROM sqlite_master WHERE type='table'")==before
    r=run(db,src,apply=True)
    assert r['paid_orders']==2 and r['paid_cents']==6200
    assert len(db.query('SELECT * FROM orders'))==3
    assert len(db.query('SELECT * FROM entitlements'))==1
    assert db.one('SELECT * FROM users')['is_admin']==0
    assert db.one('SELECT * FROM manual_adjustments')['amount']==100
    assert all(o['status']=='legacy_paid' for o in db.query('SELECT * FROM orders'))
    assert len(db.query("SELECT * FROM legacy_ledger_rows WHERE kind='entitlements'"))==4
    assert run(db,src,apply=True)['new_users']==0
    c=sqlite3.connect(src);c.execute('UPDATE orders SET amount_minor=3200 WHERE order_id="renew"');c.commit();c.close()
    with pytest.raises(ValueError,match='changed'):run(db,src,apply=True)
    assert db.one('SELECT sum(price_cents) total FROM orders')['total']==6200

@pytest.mark.parametrize('change',[{'source_account_id':'other'},{'user_id':'other'},{'handoff_verified':False},{'account_alias':'wrong'}])
def test_conflict_atomic(tmp_path,change):
    src=source(tmp_path/'source');db=Database(tmp_path/'target');m=mapping();m['e'].update(change)
    with pytest.raises(ValueError):run(db,src,apply=True,grants=m)
    assert not db.query('SELECT * FROM users')

def test_missing_grant_and_identity_collision(tmp_path):
    src=source(tmp_path/'source');db=Database(tmp_path/'target')
    with pytest.raises(ValueError):run(db,src,apply=True,grants={})
    with db.transaction() as c:c.execute("INSERT INTO users(id,email,password_hash,verified_at,created_at) VALUES ('other','a@example.test','test',1,1)")
    with pytest.raises(ValueError,match='collision'):run(db,src,apply=True)
    assert not db.query('SELECT * FROM orders')
