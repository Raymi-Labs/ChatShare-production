"""Implementation unit checks independent of protected acceptance tests."""
import asyncio
import hashlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from chatshare_site import epay
from chatshare_site.web import create_app


class Mail:
    def __init__(self):self.values={}
    async def send_code(self,email,code,purpose):self.values[email,purpose]=code
class Mirror:
    async def capacity(self,*a):return {'available_seats':1,'total_seats':1}
    async def reserve(self,*a):return {'reservation_id':'reserve','reserved_until':1900000900}
    async def activate(self,*a):return {'grant_id':'g','tier':'plus','pool_policy':'shared_5','expires_at':1902592000,'retain_until':1902851200}
@pytest.fixture
def env(tmp_path):
    settings=dict(database_path=str(tmp_path/'db'),base_url='http://testserver',session_secret='x'*40,testing=True,secure_cookies=False,epay_url='https://pay.test',epay_pid='p',epay_key='k',mirror_url='https://mirror.test')
    mail=Mail();app=create_app(settings,mirror=Mirror(),mailer=mail,clock=lambda:1900000000)
    with TestClient(app) as client:yield client,mail,app

def post(c,path,payload):return c.post(path,json=payload,headers={'x-csrf-token':c.get('/api/session').json()['csrf_token']})
def register(c,m):
    post(c,'/api/auth/code',dict(email='a@example.test',purpose='register'))
    r=post(c,'/api/auth/register',dict(email='a@example.test',password='password123',code=m.values['a@example.test','register']))
    assert r.status_code==200

def test_health_and_provider_failure_do_not_create_sessions(env):
    c,m,app=env
    for _ in range(3):assert c.get('/healthz').status_code==200
    assert c.get('/payments/epay/notify?sign=no').status_code==400
    assert app.state.service.db.one('SELECT COUNT(*) AS n FROM sessions')['n']==0

def test_password_reset_revokes_existing_login(env):
    c,m,app=env;register(c,m)
    post(c,'/api/auth/code',dict(email='a@example.test',purpose='reset'))
    r=post(c,'/api/auth/reset',dict(email='a@example.test',password='new-password123',code=m.values['a@example.test','reset']))
    assert r.status_code==200
    assert c.get('/api/session').json()['user'] is None
    assert post(c,'/api/auth/login',dict(email='a@example.test',password='new-password123')).status_code==200
    assert post(c,'/api/auth/reset',dict(email='a@example.test',password='new-password123',code=m.values['a@example.test','reset'])).status_code==400

def test_foreign_origin_rejected_even_with_csrf(env):
    c,m,app=env;register(c,m);token=c.get('/api/session').json()['csrf_token']
    assert c.post('/api/auth/logout',json={},headers={'x-csrf-token':token,'origin':'https://evil.test'}).status_code==403
    assert c.get('/api/session').json()['user'] is not None

def test_duplicate_request_conflicts_and_payment_amount_snapshot(env):
    c,m,app=env;register(c,m)
    p=dict(product_id='plus-shared_5-month',request_key='same-order-key-123')
    a=post(c,'/api/orders',dict(p,price_cents=1));b=post(c,'/api/orders',p)
    assert a.status_code==b.status_code==200
    assert a.json()['order']['id']==b.json()['order']['id']
    assert a.json()['order']['price_cents']==3800
    assert post(c,'/api/orders',dict(p,product_id='pro-shared_5-month')).status_code==409

def test_epay_strict_money_and_duplicates(env):
    c,m,app=env;register(c,m)
    for s in ['31.000',' 31.00','1e2','-1.00','+31','31.','NaN','Infinity','３１.００','31\n','1000000000']:
        with pytest.raises(ValueError):epay.cents(s)
    assert epay.cents('31.00')==3100
    assert c.get('/payments/epay/notify?pid=p&pid=p').status_code==400

def test_code_attempts_are_bounded_and_not_plaintext(env):
    c,m,app=env
    post(c,'/api/auth/code',dict(email='a@example.test',purpose='register'))
    real=m.values['a@example.test','register']
    stored=app.state.service.db.one('SELECT * FROM challenges')
    assert stored['code_hash']!=real and len(stored['code_hash'])==64
    for _ in range(5):assert post(c,'/api/auth/register',dict(email='a@example.test',password='password123',code='not-valid')).status_code==400
    assert post(c,'/api/auth/register',dict(email='a@example.test',password='password123',code=real)).status_code==400

def test_legacy_paid_cannot_reactivate_from_late_callback(env):
    c,m,app=env;register(c,m)
    from chatshare_site.service import BusinessError
    uid=app.state.service.db.one('SELECT id FROM users')['id']
    order=asyncio.run(app.state.service.create_order(uid,'plus-shared_5-month','test-legacy-callback'))
    with app.state.service.db.transaction() as db:db.execute("UPDATE orders SET status='legacy_paid' WHERE id=?",(order['id'],))
    fields=dict(pid='p',trade_no='new-txn',out_trade_no=order['id'],type='alipay',money='31.00',trade_status='TRADE_SUCCESS')
    fields['sign']=epay.sign(fields,'k')
    with pytest.raises(BusinessError):asyncio.run(app.state.service.payment(fields))
    assert app.state.service.db.one('SELECT status FROM orders')['status']=='legacy_paid'
    assert not app.state.service.db.query('SELECT * FROM payment_events')

def test_original_callback_route_keeps_signature_gate(env):
    c,m,app=env
    assert c.get('/pay/epay/notify?sign=invalid').status_code==400
    assert c.post('/pay/epay/notify',data={'sign':'invalid'}).status_code==400
    assert app.state.service.db.one('SELECT count(*) n FROM sessions')['n']==0

@pytest.mark.parametrize('text,expected', [('31',3100),('31.0',3100),('31.00',3100),('0.1',10),('0.01',1),('12.34',1234),('999999999.99',99999999999)])
def test_epay_decimal_amounts_are_exact(text,expected):
    assert epay.cents(text)==expected

@pytest.mark.parametrize('path', ['/payments/epay/notify','/pay/epay/notify'])
@pytest.mark.parametrize('method', ['GET','POST'])
@pytest.mark.parametrize('amount', ['38','38.0','38.00'])
def test_provider_money_formats_activate_once(env,path,method,amount):
    c,m,app=env;register(c,m)
    order=post(c,'/api/orders',dict(product_id='plus-shared_5-month',request_key='provider-format-order')).json()['order']
    fields=dict(pid='p',trade_no='provider-transaction',out_trade_no=order['id'],type='alipay',money=amount,trade_status='TRADE_SUCCESS')
    # Sign independently, as the provider does, over the unmodified wire value.
    canonical='&'.join(f'{k}={fields[k]}' for k in sorted(fields))
    fields['sign']=hashlib.md5((canonical+'k').encode()).hexdigest();fields['sign_type']='MD5'
    def notify(payload):return c.get(path,params=payload) if method=='GET' else c.post(path,data=payload)
    assert notify(fields).text=='success'
    c.portal.call(app.state.service.reconcile_pending)
    active=c.get('/api/orders/'+order['id']).json()['order']
    assert active['status']=='active'
    assert notify(fields).text=='success'
    c.portal.call(app.state.service.reconcile_pending)
    assert c.get('/api/orders/'+order['id']).json()['order']['expires_at']==active['expires_at']
    assert app.state.service.db.one('SELECT count(*) n FROM payment_events')['n']==1
    assert app.state.service.db.one('SELECT count(*) n FROM entitlements')['n']==1
    # Equal numeric value does not permit changing the signed text.
    altered=dict(fields,money='38.00' if amount!='38.00' else '38')
    assert notify(altered).status_code==400

@pytest.mark.parametrize('override', [{'money':'30'},{'money':'31.001'},{'money':'3.1e1'},{'pid':'other'},{'type':'wxpay'},{'trade_status':'WAIT_BUYER_PAY'}])
def test_compatible_money_keeps_payment_gates(env,override):
    c,m,app=env;register(c,m)
    order=post(c,'/api/orders',dict(product_id='plus-shared_5-month',request_key='provider-rejected-order')).json()['order']
    fields=dict(pid='p',trade_no='provider-transaction',out_trade_no=order['id'],type='alipay',money='31',trade_status='TRADE_SUCCESS')
    fields.update(override);fields['sign']=epay.sign(fields,'k')
    assert c.get('/payments/epay/notify',params=fields).status_code==400
    assert c.get('/api/orders/'+order['id']).json()['order']['status']=='pending_payment'
    assert app.state.service.db.one('SELECT count(*) n FROM payment_events')['n']==0
