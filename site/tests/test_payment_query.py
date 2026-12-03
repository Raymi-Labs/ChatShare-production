"""Missed notifications recover through trusted queries without double delivery."""
import asyncio
import json
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from chatshare_site import epay, payment_query
from chatshare_site.db import Database
from chatshare_site.payment_query import PaymentQuery, QueryError, verified_result
from chatshare_site.service import Service
from test_business_edges import env, post, register  # noqa: F401


def order(env):
    c,m,app=env;register(c,m)
    return post(c,'/api/orders',dict(product_id='plus-shared_5-month',request_key='query-order-123456')).json()['order']


def response(cfg,o,**changes):
    return dict(dict(code=1,pid=cfg.epay_pid,out_trade_no=o['id'],type='alipay',money='31.00',status=1,trade_no='real-trade'),**changes)


class Provider:
    def __init__(self,cfg,data):self.cfg=cfg;self.data=data;self.calls=0
    async def query(self,o):
        self.calls+=1
        await asyncio.sleep(0)
        if isinstance(self.data,Exception):raise self.data
        return verified_result(self.cfg,o,self.data)


def setup(env,**changes):
    o=order(env);s=env[2].state.service
    p=Provider(s.settings,response(s.settings,o,**changes));s.payment_query=p
    return o,s,p


def test_missed_callback_recovers_and_late_notification_is_idempotent(env):
    o,s,p=setup(env)
    s.clock=lambda:o['created_at']+31
    assert asyncio.run(s.reconcile_payments())=={'processed':1}
    assert s.order(o['user_id'],o['id'])['status']=='paid_pending'
    asyncio.run(s.reconcile_pending())
    before=s.order(o['user_id'],o['id'])
    fields=dict(pid=s.settings.epay_pid,trade_no='real-trade',out_trade_no=o['id'],type='alipay',money='31',trade_status='TRADE_SUCCESS')
    fields['sign']=epay.sign(fields,s.settings.epay_key)
    assert env[0].get('/payments/epay/notify',params=fields).text=='success'
    asyncio.run(s.reconcile_pending())
    after=s.order(o['user_id'],o['id'])
    assert after['status']=='active' and after['expires_at']==before['expires_at']
    assert s.db.one('SELECT count(*) n FROM payment_events')['n']==1
    assert s.db.one('SELECT count(*) n FROM entitlements')['n']==1
    assert s.db.one("SELECT actor FROM audit WHERE action='payment.confirmed'")['actor']=='epay-query'


@pytest.mark.parametrize('changes,reason',[
    ({'pid':'other'},'identity_mismatch'),({'out_trade_no':'foreign'},'identity_mismatch'),
    ({'money':'30.99'},'amount_mismatch'),({'money':31.0},'invalid_amount'),
    ({'type':'wxpay'},'method_mismatch'),({'status':2},'payment_not_successful'),
    ({'status':True},'invalid_status'),({'code':True},'provider_rejected'),
    ({'trade_no':''},'invalid_transaction'),({'code':-1},'order_not_found'),
])
def test_untrusted_query_fields_never_create_payment(env,changes,reason):
    o,s,p=setup(env,**changes)
    assert asyncio.run(s.check_payment(o['id'],manual=True))=={'result':'error'}
    assert s.order(o['user_id'],o['id'])['status']=='pending_payment'
    assert s.db.one('SELECT count(*) n FROM payment_events')['n']==0
    assert s.db.one('SELECT error_code FROM payment_checks')['error_code']==reason


def test_unpaid_retry_persists_across_restart_and_then_recovers(env):
    o,s,p=setup(env,status=0);now=[o['created_at']+31];s.clock=lambda:now[0]
    asyncio.run(s.reconcile_payments());assert p.calls==1
    restarted=Service(s.settings,s.mirror,s.mailer,s.clock,payment_query=p)
    asyncio.run(restarted.reconcile_payments());assert p.calls==1
    now[0]+=61;p.data['status']=1
    asyncio.run(restarted.reconcile_payments());assert p.calls==2
    assert restarted.order(o['user_id'],o['id'])['status']=='paid_pending'


def test_concurrent_manual_checks_and_callback_record_once(env):
    o,s,p=setup(env)
    async def run():
        async def callback():
            await asyncio.sleep(0)
            s.record_payment(o['id'],'real-trade',3100,'epay')
        return await asyncio.gather(s.check_payment(o['id'],manual=True),s.check_payment(o['id'],manual=True),callback())
    asyncio.run(run());assert p.calls==1
    assert s.db.one('SELECT count(*) n FROM payment_events')['n']==1
    asyncio.run(s.reconcile_pending())
    assert s.db.one('SELECT count(*) n FROM entitlements')['n']==1


def test_provider_error_is_redacted_and_does_not_block_callback(env,capsys):
    o,s,p=setup(env);p.data=RuntimeError('SECRET-KEY https://pay.test/?key=SECRET-KEY')
    assert asyncio.run(s.check_payment(o['id'],manual=True))['result']=='error'
    assert 'SECRET-KEY' not in capsys.readouterr().out
    s.record_payment(o['id'],'real-trade',3100,'epay')
    asyncio.run(s.reconcile_pending())
    assert s.order(o['user_id'],o['id'])['status']=='active'


def test_api_permissions_csrf_and_persistent_feedback(env):
    o,s,p=setup(env,status=0);c=env[0];path='/api/orders/'+o['id']+'/check-payment'
    assert c.post(path,json={}).status_code==403
    assert post(c,path,{}).json()['result']=='unpaid'
    assert post(c,path,{}).json()['result']=='cooldown' and p.calls==1
    assert post(c,'/api/orders/foreign/check-payment',{}).status_code==404
    assert post(c,'/api/admin/orders/'+o['id']+'/check-payment',{}).status_code==403
    page=c.get('/orders/'+o['id']).text
    assert '我已付款，查询结果' in page and 'data-payment-status' in page
    post(c,'/api/auth/logout',{})
    assert post(c,path,{}).status_code==401


def test_other_customer_cannot_query_order(env):
    o,s,p=setup(env);c,m,app=env
    post(c,'/api/auth/logout',{})
    post(c,'/api/auth/code',dict(email='other@example.test',purpose='register'))
    post(c,'/api/auth/register',dict(email='other@example.test',password='password123',code=m.values['other@example.test','register']))
    assert post(c,'/api/orders/'+o['id']+'/check-payment',{}).status_code==404 and p.calls==0


def test_automatic_window_and_cancelled_late_payment(env):
    o,s,p=setup(env)
    with s.db.transaction() as c:c.execute("UPDATE orders SET status='cancelled' WHERE id=?",(o['id'],))
    s.clock=lambda:o['created_at']+8*86400
    assert asyncio.run(s.reconcile_payments())['processed']==0
    assert asyncio.run(s.check_payment(o['id'],manual=True))['result']=='paid'
    assert s.order(o['user_id'],o['id'])['status']=='paid_pending'


def test_shutdown_claim_expires_and_error_appears_in_admin(env):
    o,s,p=setup(env);now=[o['created_at']+31];s.clock=lambda:now[0]
    with s.db.transaction() as c:c.execute('INSERT INTO payment_checks(order_id,claim_until) VALUES (?,?)',(o['id'],now[0]+60))
    assert asyncio.run(s.reconcile_payments())['processed']==0
    now[0]+=61;p.data=QueryError('provider_unavailable')
    asyncio.run(s.reconcile_payments())
    assert s.payment_attention()[0]['error_code']=='provider_unavailable'


def test_additive_schema_upgrade_is_repeatable_and_preserves_old_tables(tmp_path):
    path=tmp_path/'old.db'
    # Model the immediately preceding production schema, not an empty database.
    from chatshare_site.db import SCHEMA
    old='\n'.join(line for line in SCHEMA.splitlines() if 'payment_checks' not in line)
    c=sqlite3.connect(path);c.executescript(old)
    c.execute("INSERT INTO audit(actor,action,object_id,reason,at) VALUES ('old','test','x','keep',1)");c.commit();c.close()
    Database(path);Database(path)
    c=sqlite3.connect(path)
    assert c.execute('SELECT reason FROM audit').fetchone()[0]=='keep'
    assert c.execute('PRAGMA quick_check').fetchone()[0]=='ok'
    # Previous application can still use its schema against the same current DB.
    c.executescript(old);assert c.execute('SELECT count(*) FROM payment_checks').fetchone()[0]==0
    c.close()


@pytest.mark.parametrize('status,payload,reason',[(302,b'','provider_http_error'),(200,b'<html>bad</html>','invalid_response'),(200,b'x'*65537,'response_too_large')])
def test_transport_rejects_redirect_html_and_large_bodies(env,monkeypatch,status,payload,reason):
    o,s,p=setup(env)
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):yield payload
    def handler(req):return httpx.Response(status,stream=Stream())
    monkeypatch.setattr(payment_query.httpx,'AsyncHTTPTransport',lambda **kw:httpx.MockTransport(handler))
    with pytest.raises(QueryError,match=reason):asyncio.run(PaymentQuery(s.settings).query(o))


def test_query_transport_never_logs_credentials_at_debug(env,monkeypatch,caplog):
    o,s,p=setup(env);secret='private-merchant-secret';cfg=replace(s.settings,epay_key=secret)
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):yield json.dumps(response(cfg,o)).encode()
    def handler(req):
        assert req.url.params['key']==secret and req.url.params['out_trade_no']==o['id']
        return httpx.Response(200,stream=Stream())
    monkeypatch.setattr(payment_query.httpx,'AsyncHTTPTransport',lambda **kw:httpx.MockTransport(handler))
    with caplog.at_level(logging.DEBUG):assert asyncio.run(PaymentQuery(cfg).query(o))==('real-trade',3100)
    assert secret not in caplog.text


def test_batch_and_concurrency_are_bounded(env):
    o,s,p=setup(env,status=0)
    original=s.order(o['user_id'],o['id'])
    with s.db.transaction() as c:
        for i in range(11):
            clone=dict(original,id='batch-'+str(i),request_key='batch-key-'+str(i))
            c.execute('INSERT INTO orders('+','.join(clone)+') VALUES ('+','.join('?' for _ in clone)+')',tuple(clone.values()))
    now=o['created_at']+31;s.clock=lambda:now
    class Slow:
        current=0;maximum=0;calls=0
        async def query(self,o):
            self.current+=1;self.calls+=1;self.maximum=max(self.current,self.maximum)
            await asyncio.sleep(.01);self.current-=1
            return None
    slow=Slow();s.payment_query=slow
    assert asyncio.run(s.reconcile_payments())['processed']==10
    assert slow.calls==10 and slow.maximum==2
    assert asyncio.run(s.reconcile_payments())['processed']==2


def test_provider_timeout_and_unique_transaction_conflict_are_retryable(env):
    o,s,p=setup(env);p.data=asyncio.TimeoutError()
    assert asyncio.run(s.check_payment(o['id'],manual=True))['result']=='error'
    assert s.db.one('SELECT error_code FROM payment_checks')['error_code']=='provider_timeout'
    s.clock=lambda:o['created_at']+61;p.data=response(s.settings,o)
    s.record_payment(o['id'],'different-trade',3100,'epay')
    with pytest.raises(Exception):s.record_payment(o['id'],'real-trade',3100,'epay-query')
    assert s.db.one('SELECT count(*) n FROM payment_events')['n']==1


def test_callback_rejection_classification_does_not_echo_payload(env,capsys):
    c,m,app=env
    assert c.get('/payments/epay/notify',params={'sign':'PRIVATE','pid':'PRIVATE'}).status_code==400
    logs=capsys.readouterr().out
    assert 'invalid_signature' in logs and 'PRIVATE' not in logs
