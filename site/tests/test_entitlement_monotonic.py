"""Real reconciliation must not roll back a newer compensation or renewal."""
import asyncio
from types import SimpleNamespace

import pytest
from chatshare_site.service import Service


@pytest.mark.parametrize('renewal',[False,True])
@pytest.mark.parametrize('incoming,current_status,expected_status',[(2000,'active','active'),(2000,'revoked','revoked'),(3000,'expired','active'),(2100,'active','active')])
def test_delayed_grant_preserves_newer_rights_and_order_fact(tmp_path,renewal,incoming,current_status,expected_status):
    class Mirror:
        async def activate(self,*args):return self.result()
        async def renew(self,*args):return self.result()
        def result(self):
            # Simulate another worker completing compensation while our old response is in flight.
            with service.db.transaction() as c:
                c.execute('UPDATE entitlements SET expires_at=2100,retain_until=9000,status=?,updated_at=99 WHERE id=?',(current_status,'e'))
            return dict(grant_id='g',expires_at=incoming,retain_until=incoming+100,activated_at=10)
    service=Service(SimpleNamespace(database_path=str(tmp_path/'business.sqlite3')),Mirror(),None,lambda:100)
    with service.db.transaction() as c:
        c.execute("INSERT INTO users(id,email,password_hash,verified_at,created_at) VALUES ('u','fixture@example.test','hash',1,1)")
        c.execute("INSERT INTO entitlements VALUES ('e','u','g','plus','shared_3',2000,2100,'original','active',1)")
        c.execute("""INSERT INTO orders(id,user_id,request_key,request_body,product_id,tier,pool_policy,duration_seconds,retention_seconds,price_cents,title,status,reservation_id,renew_grant_id,expected_expires_at,created_at,paid_at) VALUES ('o','u','key','{}','plus-shared_3-day','plus','shared_3',86400,0,100,'test','paid_pending','r',?,1000,1,2)""",('g' if renewal else None,))
    assert asyncio.run(service.reconcile_pending())=={'processed':1}
    order=service.db.one("SELECT * FROM orders WHERE id='o'")
    assert order['status']=='active' and order['expires_at']==incoming and order['grant_id']=='g'
    ent=service.db.one("SELECT * FROM entitlements WHERE id='e'")
    assert ent['expires_at']==max(2100,incoming)
    assert ent['retain_until']==9000
    assert ent['status']==expected_status
    assert ent['account_alias']=='original'
    assert ent['updated_at']==(99 if incoming<2100 else 100)
