"""Independent TC01/03/06/08 HTTP acceptance; fake providers, real app/database.

No fake frontend acceptance: these exercise actual site routes and persistence.
The synthetic mirror tracks logical grants independently of request count.
"""
import hashlib
import importlib
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient


class Clock:
    def __init__(self): self.at=1793000000
    def __call__(self): return self.at


class Mail:
    def __init__(self): self.sent=[]
    async def send_code(self,email,code,purpose): self.sent.append((email,str(code),purpose))
    def code(self,email,purpose):
        return next(code for address,code,kind in reversed(self.sent) if address.lower()==email.lower() and kind==purpose)


class Mirror:
    def __init__(self,clock):
        self.clock=clock;self.holds={};self.grants={};self.activations={};self.fail_activation=False
    async def capacity(self,tier,pool_policy): return {'available_seats':5,'total_seats':5}
    async def reserve(self,subject_ref,tier,pool_policy,duration_seconds,request_key):
        if request_key not in self.holds:
            self.holds[request_key]={'reservation_id':f'R-{len(self.holds)+1}','tier':tier,'pool_policy':pool_policy,'duration_seconds':duration_seconds,'reserved_until':self.clock()+900,'state':'reserved','subject_ref':subject_ref}
        return dict(self.holds[request_key])
    async def activate(self,reservation_id,request_key):
        if self.fail_activation: raise RuntimeError('synthetic control unavailable')
        if request_key not in self.activations:
            hold=next(h for h in self.holds.values() if h['reservation_id']==reservation_id)
            duration=hold['duration_seconds'];gid=f'G-{len(self.grants)+1}'
            g={'grant_id':gid,'tier':hold['tier'],'pool_policy':hold['pool_policy'],'expires_at':self.clock()+duration,'retain_until':self.clock()+duration+{86400:0,604800:86400,2592000:259200}[duration],'released_at':None,'account_alias':'synthetic-plus'}
            self.grants[gid]=g;self.activations[request_key]=g
        return dict(self.activations[request_key])
    async def renew(self,grant_id,duration_seconds,expected_expires_at,request_key):
        if request_key not in self.activations:
            g=dict(self.grants[grant_id]);assert g['expires_at']==expected_expires_at
            g['expires_at']=max(self.clock(),g['expires_at'])+duration_seconds
            g['retain_until']=g['expires_at']+{86400:0,604800:86400,2592000:259200}[duration_seconds]
            self.grants[grant_id]=g;self.activations[request_key]=g
        return dict(self.activations[request_key])
    async def get_grant(self,grant_id): return dict(self.grants[grant_id])
    async def health(self,grant_id):
        assert grant_id in self.grants
        return {'status':'unknown','message':'Synthetic provider has no upstream observation.','checked_at':None}
    async def entry(self,grant_id):
        if self.grants[grant_id]['expires_at']<=self.clock(): raise RuntimeError('expired')
        return {'entry_url':'https://mirror.example.test/enter?t=synthetic-single-use'}
    async def cancel(self,reservation_id): return {'reservation_id':reservation_id,'state':'cancelled'}


@pytest.fixture
def env(tmp_path):
    web=importlib.import_module('chatshare_site.web')
    clock=Clock();mirror=Mirror(clock);mail=Mail()
    settings={'database_path':str(tmp_path/'business.sqlite3'),'base_url':'http://testserver','session_secret':'synthetic-session-key-not-used-in-production-123456','epay_url':'https://pay.example.test','epay_pid':'synthetic-merchant','epay_key':'synthetic-payment-secret','mirror_url':'https://mirror.example.test','mirror_client_id':'business','mirror_secret':'synthetic-mirror-key-not-real-123456789','secure_cookies':False,'testing':True}
    def make(): return web.create_app(settings,mirror=mirror,mailer=mail,clock=clock)
    return make,settings,clock,mirror,mail


def csrf(client):
    r=client.get('/api/session');assert r.status_code==200,r.text
    return {'x-csrf-token':r.json()['csrf_token']}


def post(client,path,data): return client.post(path,json=data,headers=csrf(client))


def register(client,mail,email='alice@example.test'):
    r=post(client,'/api/auth/code',{'email':email,'purpose':'register'});assert r.status_code in (200,202),r.text
    r=post(client,'/api/auth/register',{'email':email,'password':'Synthetic-Passphrase-42','code':mail.code(email,'register')});assert r.status_code in (200,201),r.text
    user=client.get('/api/session').json()['user'];assert user['id'];return user


def create_order(client,key='order-idempotency-0001'):
    catalog=client.get('/api/products').json()['products']
    product=next(p for p in catalog if p['tier']=='plus' and p['pool_policy']=='shared_5' and p['duration_seconds']==2592000)
    r=post(client,'/api/orders',{'product_id':product['product_id'],'request_key':key});assert r.status_code in (200,201),r.text
    order=r.json()['order'];assert order['price_cents']==3800
    return order


def callback(order,settings,*,money='38.00',trade='PROVIDER-TRADE-1'):
    fields={'pid':settings['epay_pid'],'trade_no':trade,'out_trade_no':order['id'],'type':'alipay','name':'ChatShare test','money':money,'trade_status':'TRADE_SUCCESS'}
    canonical='&'.join(f'{k}={fields[k]}' for k in sorted(fields))
    fields['sign']=hashlib.md5((canonical+settings['epay_key']).encode()).hexdigest()
    fields['sign_type']='MD5'
    return fields


def notify(client,fields): return client.get('/payments/epay/notify?'+urlencode(fields))


def test_verified_email_password_and_code_resolve_same_identity(env):
    make,_,_,_,mail=env
    with TestClient(make()) as client:
        first=register(client,mail)
        assert post(client,'/api/auth/logout',{}).status_code in (200,204)
        r=post(client,'/api/auth/login',{'email':'ALICE@example.test','password':'Synthetic-Passphrase-42'});assert r.status_code==200,r.text
        assert client.get('/api/session').json()['user']['id']==first['id']
        post(client,'/api/auth/logout',{})
        r=post(client,'/api/auth/code',{'email':'alice@example.test','purpose':'login'});assert r.status_code in (200,202)
        r=post(client,'/api/auth/login',{'email':'alice@example.test','code':mail.code('alice@example.test','login')});assert r.status_code==200,r.text
        assert client.get('/api/session').json()['user']['id']==first['id']
        post(client,'/api/auth/logout',{})
        replay=post(client,'/api/auth/login',{'email':'alice@example.test','code':mail.code('alice@example.test','login')})
        assert replay.status_code>=400,'consumed login code must not be reusable'


def test_csrf_is_required_for_cookie_authenticated_mutation(env):
    make,_,_,_,mail=env
    with TestClient(make()) as client:
        register(client,mail)
        response=client.post('/api/orders',json={'product_id':'plus-shared_5-month','request_key':'csrf-bypass-attempt'})
        assert response.status_code in (400,403)


def test_customer_cannot_read_another_order_or_business_admin(env):
    make,_,_,_,mail=env;app=make()
    with TestClient(app) as alice, TestClient(app) as bob:
        register(alice,mail);order=create_order(alice)
        register(bob,mail,'bob@example.test')
        assert bob.get('/api/orders/'+order['id']).status_code==404
        assert alice.get('/admin',follow_redirects=False).status_code in (302,303,401,403)
        assert order['id'] not in {o['id'] for o in bob.get('/api/orders').json()['orders']}


def test_signed_wrong_amount_and_tampered_signature_never_activate(env):
    make,settings,_,mirror,mail=env
    with TestClient(make()) as client:
        register(client,mail);order=create_order(client)
        bad=callback(order,settings);bad['sign']='0'*32
        result=notify(client,bad);assert result.text.strip()!='success'
        result=notify(client,callback(order,settings,money='0.01'));assert result.text.strip()!='success'
        assert mirror.grants=={}
        stored=client.get('/api/orders/'+order['id']).json()['order']
        assert stored['status']=='pending_payment' and stored.get('expires_at') is None


def test_duplicate_callback_and_return_url_cannot_double_activate(env):
    make,settings,clock,mirror,mail=env
    with TestClient(make()) as client:
        register(client,mail);order=create_order(client)
        client.get('/payments/epay/return?out_trade_no='+order['id']+'&trade_status=TRADE_SUCCESS')
        assert mirror.grants=={},'browser return is not payment proof'
        fields=callback(order,settings)
        assert notify(client,fields).text.strip()=='success'
        client.portal.call(client.app.state.service.reconcile_pending)
        first=client.get('/api/orders/'+order['id']).json()['order']
        assert first['status']=='active'
        assert first['expires_at']==clock()+2592000
        clock.at+=120
        assert notify(client,fields).text.strip()=='success'
        client.portal.call(client.app.state.service.reconcile_pending)
        second=client.get('/api/orders/'+order['id']).json()['order']
        assert second['expires_at']==first['expires_at']
        assert second['grant_id']==first['grant_id'] and len(mirror.grants)==1
        assert len(client.get('/api/entitlements').json()['entitlements'])==1


def test_paid_pending_survives_restart_without_consuming_time(env):
    make,settings,clock,mirror,mail=env;mirror.fail_activation=True
    with TestClient(make()) as client:
        register(client,mail);order=create_order(client)
        assert notify(client,callback(order,settings)).text.strip()=='success'
        pending=client.get('/api/orders/'+order['id']).json()['order']
        assert pending['status']=='paid_pending'
        assert pending.get('activated_at') is None and pending.get('expires_at') is None
    clock.at+=3600;mirror.fail_activation=False
    with TestClient(make()) as restarted:
        restarted.portal.call(restarted.app.state.service.reconcile_pending)
        login=post(restarted,'/api/auth/login',{'email':'alice@example.test','password':'Synthetic-Passphrase-42'});assert login.status_code==200
        completed=restarted.get('/api/orders/'+order['id']).json()['order']
        assert completed['status']=='active'
        assert completed['expires_at']==clock()+2592000
        assert len(mirror.grants)==1


def test_customer_group_is_public_and_uses_original_qr(env):
    make,_,_,_,_=env
    with TestClient(make()) as client:
        for path in ('/plans','/help'):
            r=client.get(path);assert r.status_code==200,r.text
            assert '1126584370' in r.text and '/static/community-qq.png' in r.text
            assert '模拟付款' not in r.text,'prototype controls must not enter real public pages'
        qr=client.get('/static/community-qq.png');assert qr.status_code==200
        assert hashlib.sha256(qr.content).hexdigest()=='0fc39996cff609eb2ba7dc8193706e9ffe1323def52c39b7953960db2b5417ba'
