import asyncio
import concurrent.futures
import pytest
from fastapi.testclient import TestClient
from chatshare_site.web import create_app
from chatshare_site.service import BusinessError,Service
from chatshare_site.campaign import DAY
from chatshare_site.adapters import MirrorError

class Mirror:
    def __init__(self,clock):self.clock=clock;self.reservations={};self.grants={};self.calls={};self.available=24;self.fail_after=False
    async def capacity(self,*a):return {'available_seats':self.available}
    async def reserve(self,uid,tier,policy,duration,key):
        if self.available==0:raise MirrorError('capacity_unavailable',409)
        self.reservations.setdefault(key,dict(reservation_id=key,reserved_until=self.clock()+900,duration=duration,uid=uid))
        return self.reservations[key]
    async def activate(self,rid,key):
        if key not in self.grants:
            d=self.reservations[rid]['duration'];self.grants[key]=dict(grant_id=key,tier='plus',pool_policy='shared_5',expires_at=self.clock()+d,retain_until=self.clock()+d,activated_at=self.clock())
        return self.grants[key]
    async def cancel(self,*args):pass
    async def compensate(self,gid,seconds,expected,key,*args):
        self.calls[key]=self.calls.get(key,0)+1
        self.grants.setdefault(key,dict(grant_id=gid,tier='plus',pool_policy='shared_5',expires_at=expected+seconds,retain_until=expected+seconds,released_at=None))
        if self.fail_after:self.fail_after=False;raise TimeoutError()
        return self.grants[key]

@pytest.fixture
def env(tmp_path):
    tick=[1900000000];clock=lambda:tick[0];m=Mirror(clock)
    app=create_app(dict(database_path=str(tmp_path/'business.sqlite3'),base_url='http://testserver',session_secret='x'*40,testing=True,secure_cookies=False,epay_url='https://pay.test',epay_pid='p',epay_key='k'),mirror=m,clock=clock)
    s=app.state.service
    def add(uid):
        with s.db.transaction() as c:c.execute("INSERT INTO users(id,email,password_hash,verified_at,is_admin,created_at) VALUES (?,?,?,1,0,?)",(uid,uid+'@example.test','unused',tick[0]))
        return uid
    for u in ('buyer','inviter','other'):add(u)
    cfg=s.campaign.configure('admin',dict(version=1,enabled=True,starts_at=tick[0],ends_at=tick[0]+14*DAY,coverage_until=tick[0]+80*DAY,coverage_note='mock subscription coverage verified'))
    return s,m,tick,app,add

def buy(s,uid='buyer',pid='plus-shared_5-week',key='first-key-123',promo=True):
    return asyncio.run(s.create_order(uid,pid,key,campaign_version=s.campaign.config()['version'] if promo else None))
def pay(s,o):
    s.record_payment(o['id'],'txn:'+o['id'],o['price_cents'],'epay-query');asyncio.run(s.reconcile_pending())
def inviter(s):
    o=buy(s,'inviter',promo=False);pay(s,o)
    code=s.campaign.profile('inviter')['link'].rsplit('/',1)[1];s.campaign.bind('buyer',code)
    return o

def test_bonus_payment_replay_and_delayed_reward(env):
    s,m,t,app,add=env;inviter(s)
    o=buy(s);assert o['duration_seconds']==9*DAY and o['price_cents']==1200
    assert buy(s)['id']==o['id'];pay(s,o);pay(s,o)
    asyncio.run(s.campaign.reconcile());r=s.db.one('SELECT * FROM campaign_rewards');assert r['state']=='pending'
    t[0]+=7*DAY;asyncio.run(s.campaign.reconcile())
    r=s.db.one('SELECT * FROM campaign_rewards');assert r['state']=='ready' # inviter's week expired
    asyncio.run(s.campaign.claim('inviter',r['id']));assert s.db.one('SELECT state FROM campaign_rewards')['state']=='applied'
    n=len(m.grants);asyncio.run(s.campaign.claim('inviter',r['id']));assert len(m.grants)==n

def test_auto_compensation_unknown_result_replays_same_operation(env):
    s,m,t,app,add=env;o=buy(s,'inviter','plus-shared_5-month',promo=False);pay(s,o)
    s.campaign.bind('buyer',s.campaign.profile('inviter')['link'].rsplit('/',1)[1]);o=buy(s);pay(s,o)
    t[0]+=7*DAY;m.fail_after=True;asyncio.run(s.campaign.reconcile())
    r=s.db.one('SELECT * FROM campaign_rewards');assert r['state']=='executing';expected=r['before_expires_at']+DAY
    t[0]+=31;asyncio.run(s.campaign.reconcile());assert s.db.one('SELECT * FROM campaign_rewards')['after_expires_at']==expected
    calls={k:v for k,v in m.calls.items() if k.startswith('compensation:')}
    assert len(calls)==1 and next(iter(calls.values()))==2

def test_refund_and_dispute_block_settlement(env):
    s,m,t,app,add=env;inviter(s);o=buy(s);pay(s,o)
    s.campaign.review('admin',o['id'],'dispute','customer requested investigation')
    t[0]+=8*DAY;asyncio.run(s.campaign.reconcile());assert s.db.one('SELECT state FROM campaign_rewards')['state']=='frozen'
    s.campaign.review('admin',o['id'],'clear','dispute resolved with customer');asyncio.run(s.campaign.reconcile());assert s.db.one('SELECT state FROM campaign_rewards')['state']=='ready'
    with s.db.transaction() as c:c.execute("INSERT INTO manual_adjustments VALUES ('refund',?,'refund_record',100,'partial refund',?)",(o['id'],t[0]))
    asyncio.run(s.campaign.reconcile());assert s.db.one('SELECT state FROM campaign_rewards')['state']=='frozen'

def test_eligibility_and_budget_rollback(env):
    s,m,t,app,add=env;o=buy(s,promo=False);pay(s,o)
    with pytest.raises(BusinessError):buy(s,key='different-key')
    assert not s.db.query('SELECT * FROM campaign_orders')
    with s.db.transaction() as c:c.execute('UPDATE campaign_config SET budget_cents=100')
    with pytest.raises(BusinessError):buy(s,'other')
    assert not s.db.query("SELECT * FROM orders WHERE user_id='other'")

def test_disabled_window_version_capacity_and_cost(env):
    s,m,t,app,add=env;m.available=2
    with pytest.raises(BusinessError,match='capacity'):buy(s)
    m.available=24
    with pytest.raises(BusinessError,match='quote_changed'):asyncio.run(s.create_order('buyer','plus-shared_5-day','test-key-xx',campaign_version=1))
    cfg=s.campaign.config();s.campaign.configure('admin',dict(version=cfg['version'],enabled=False))
    with pytest.raises(BusinessError):buy(s)
    assert not s.db.query('SELECT * FROM campaign_orders')

def test_five_invite_limit_does_not_remove_newbie_bonus(env):
    s,m,t,app,add=env;inviter(s);code=s.campaign.profile('inviter')['link'].rsplit('/',1)[1]
    for n in range(6):
        uid=add('new'+str(n));s.campaign.bind(uid,code);o=buy(s,uid,key='order-key-'+str(n));assert o['duration_seconds']==9*DAY
    assert len(s.db.query('SELECT * FROM campaign_rewards'))==5
    assert s.db.one('SELECT SUM(budget_cents) n FROM campaign_orders')['n']==1700

def test_cross_user_reward_and_bind_protection(env):
    s,m,t,app,add=env;inviter(s);o=buy(s);pay(s,o);t[0]+=8*DAY;asyncio.run(s.campaign.reconcile());r=s.db.one('SELECT * FROM campaign_rewards')
    with pytest.raises(BusinessError,match='not_found'):asyncio.run(s.campaign.claim('other',r['id']))
    with pytest.raises(BusinessError):s.campaign.bind('inviter',s.campaign.profile('inviter')['link'].rsplit('/',1)[1])

def test_price_snapshot_and_html_auth(env):
    s,m,t,app,add=env;o=buy(s,pid='plus-shared_5-month',promo=False);assert o['price_cents']==3800
    assert next(x for x in s.catalog() if x['product_id']=='plus-shared_3-month')['price_cents']==6800
    with TestClient(app) as c:
        assert c.get('/').status_code==200
        assert '购买7天' in c.get('/plans').text
        assert c.get('/campaign/rules').status_code==200
        assert c.get('/api/campaign/admin').status_code==401
        assert c.post('/api/campaign/config',json={}).status_code==403
        assert c.get('/rewards',follow_redirects=False).status_code==303

def test_cross_process_last_slot(env):
    s,m,t,app,add=env
    with s.db.transaction() as c:c.execute('UPDATE campaign_config SET order_limit=1')
    for u in ('race1','race2'):add(u)
    def attempt(uid):
        other=Service(s.settings,m,s.mailer,s.clock)
        try:return asyncio.run(other.create_order(uid,'plus-shared_5-day','race-key-'+uid,campaign_version=s.campaign.config()['version']))['id']
        except BusinessError:return None
    with concurrent.futures.ThreadPoolExecutor(2) as pool:results=list(pool.map(attempt,['race1','race2']))
    assert len([x for x in results if x])==1
    assert s.db.one('SELECT COUNT(*) n FROM campaign_orders')['n']==1

def test_claim_checks_refund_without_waiting_for_worker(env):
    s,m,t,app,add=env;inviter(s);o=buy(s);pay(s,o);t[0]+=8*DAY;asyncio.run(s.campaign.reconcile());r=s.db.one('SELECT * FROM campaign_rewards')
    with s.db.transaction() as c:c.execute("INSERT INTO manual_adjustments VALUES ('partial',?,'refund_record',1,'partial',?)",(o['id'],t[0]))
    with pytest.raises(BusinessError):asyncio.run(s.campaign.claim('inviter',r['id']))

def test_sold_out_reward_kept_and_retried(env):
    s,m,t,app,add=env;inviter(s);o=buy(s);pay(s,o);t[0]+=8*DAY;asyncio.run(s.campaign.reconcile());r=s.db.one('SELECT * FROM campaign_rewards');m.available=0
    asyncio.run(s.campaign.claim('inviter',r['id']));r=s.db.one('SELECT * FROM campaign_rewards');assert r['state']=='blocked'
    t[0]+=31*DAY;asyncio.run(s.campaign.reconcile());assert s.db.one('SELECT * FROM campaign_rewards')['claim_by']>t[0]
    m.available=2;asyncio.run(s.campaign.claim('inviter',r['id']));assert s.db.one('SELECT state FROM campaign_rewards')['state']=='applied'

def test_existing_database_restart_preserves_promises(env):
    s,m,t,app,add=env;o=buy(s);before=s.db.one('SELECT * FROM campaign_orders')
    other=Service(s.settings,m,s.mailer,s.clock);assert other.db.one('SELECT * FROM campaign_orders')==before
    cfg=other.campaign.config();other.campaign.configure('admin',{'version':cfg['version'],'enabled':False})
    pay(other,o);assert other.order('buyer',o['id'])['status']=='active'

def test_registered_test_identity_is_excluded(env):
    s,m,t,app,add=env;s.campaign.classify('admin','buyer',True,False,'synthetic test identity')
    with pytest.raises(BusinessError,match='not_eligible'):buy(s)
    assert not s.db.query('SELECT * FROM campaign_orders')

def test_system_failed_full_refund_restores_eligibility_but_not_cap(env):
    s,m,t,app,add=env;o=buy(s);s.record_payment(o['id'],'tx',1200,'epay-query')
    with s.db.transaction() as c:
        c.execute("UPDATE orders SET status='refunded' WHERE id=?",(o['id'],))
        c.execute("INSERT INTO manual_adjustments VALUES ('full',?,'refund_record',1200,'system failure',?)",(o['id'],t[0]))
    s.campaign.review('admin',o['id'],'system_refund','confirmed channel refund and no mirror grant')
    assert buy(s,key='new-after-refund')['id']!=o['id']
    assert s.campaign.admin()['totals']['orders']==2

def test_late_payment_after_released_first_preserves_new_order_and_pauses(env):
    s,m,t,app,add=env;o=buy(s);asyncio.run(s.cancel_order('buyer',o['id']))
    s.campaign.review('admin',o['id'],'unpaid_closed','channel closure and mirror release verified')
    new=buy(s,key='new-first-order')
    s.record_payment(o['id'],'late-txn',1200,'epay-query');asyncio.run(s.campaign.reconcile())
    assert not s.campaign.config()['enabled']
    assert s.db.one('SELECT state FROM campaign_reviews WHERE order_id=?',(o['id'],))['state']=='late_paid'
    assert s.order('buyer',new['id'])['status']=='pending_payment'
