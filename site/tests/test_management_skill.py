from dataclasses import asdict
import hashlib
from uuid import uuid4
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import httpx
import pytest

from chatshare_site.web import create_app
from chatshare_site import qa_management
from test_business_edges import env, post, register


@pytest.fixture
def scoped(env):
    previous, mail, original = env
    register(previous, mail)
    uid = previous.get('/api/session').json()['user']['id']
    with original.state.service.db.transaction() as db:
        db.execute('UPDATE users SET is_admin=1 WHERE id=?',(uid,))
    config = {**asdict(original.state.settings), 'management_skill_operator_ids':uid,
              'management_bot_token_sha256':hashlib.sha256(b'b'*43).hexdigest(),
              'management_qa_enabled':True}

    def app(**changes):
        return create_app({**config, **changes}, mirror=original.state.service.mirror, mailer=mail,
                          clock=lambda:1900000000)

    with TestClient(app()) as client:
        client.cookies.update(previous.cookies)
        yield client, app, uid


def test_bot_token_read_only_and_no_cookie_fallback(scoped):
    c, _, _ = scoped
    auth = {'x-chatshare-ops-reader':'b'*43}
    readers = c.get('/api/manage/catalog',headers=auth)
    assert readers.json()['role']=='ops-reader' and 'csrf_token' not in readers.json()
    listing = c.get('/api/manage/commercial-business/data/customers',headers=auth).json()
    assert listing['total']==1 and listing['actions']==[] and listing['create_actions']==[]
    assert c.get('/api/manage/catalog',headers={'x-chatshare-ops-reader':'x'*43}).status_code==403
    for path in ('/api/manage/skill/commercial-business/operations','/api/manage/commercial-business/operations',
                 '/api/campaign/admin','/api/auth/login','/api/manage/support-case'):
        assert c.post(path,json={},headers=auth).status_code==403
    assert c.get('/api/entitlements',headers=auth).status_code==403


def test_scoped_admin_cannot_use_legacy_or_financial_mutations(scoped):
    c, factory, uid = scoped
    assert c.get('/api/manage/catalog').json()['capabilities']['skill_operator']
    for path in ('/api/manage/commercial-business/operations','/api/orders','/api/admin/manual-adjustment',
                 '/api/manage/commercial-pool/access/grant_fixture/entry'):
        assert post(c,path,{}).status_code==403
    assert c.get('/api/entitlements/fixture/entry').status_code==403
    path = '/api/manage/skill/commercial-business/operations'
    data = dict(operation_id=uuid4().hex,resource='orders',target='fixture',version='0'*64,
                reason='fixture',action='refund-record',values={'cents':1})
    assert post(c,path,data).status_code==403
    with TestClient(factory(management_skill_operator_ids='',management_disabled_identity_ids=uid)) as old:
        old.cookies.update(c.cookies)
        assert old.get('/api/session').json()['user'] is None
        assert old.get('/api/manage/catalog').status_code==401
        assert post(old,'/api/auth/login',dict(email='a@example.test',password='password123')).status_code==403


def test_reconcile_requires_independent_payment_fact_and_returns_readback(scoped):
    c, _, uid = scoped
    db = c.app.state.service.db
    with db.transaction() as conn:
        conn.execute("""INSERT INTO orders(id,user_id,request_key,request_body,product_id,tier,pool_policy,
            duration_seconds,retention_seconds,price_cents,title,status,created_at,paid_at,next_attempt_at)
            VALUES('fixture',?,'rk','{}','p','plus','shared_5',86400,86400,100,'fixture','paid_pending',1,2,10)""",(uid,))
    version = c.get('/api/manage/commercial-business/data/orders?q=fixture').json()['rows'][0]['_version']
    data = dict(operation_id=uuid4().hex,resource='orders',target='fixture',version=version,
                reason='fixture',action='reconcile',values={})
    path = '/api/manage/skill/commercial-business/operations'
    no_proof = post(c,path,data)
    assert no_proof.status_code==409 and no_proof.json()['error']=='verified_payment_required'
    status = '/api/manage/commercial-business/operations/'
    assert c.get(status+data['operation_id']).json()['state']=='rejected'
    with db.transaction() as conn:
        conn.execute("INSERT INTO payment_events VALUES ('fixture-txn','fixture',100,2)")
    assert post(c,path,data).json()['state']=='rejected'  # original rejected operation is terminal
    data['operation_id'] = uuid4().hex
    first = post(c,path,data)
    assert first.json()['state']=='queued' and post(c,path,data).json()==first.json()
    assert c.get(status+data['operation_id']).json()['outcome']=={
        'order_state':'paid_pending','entitlement_recorded':False}


def test_owner_job_is_confirmed_by_exact_operation(scoped):
    c, _, uid = scoped
    for k,v in {'management_commercial_url':'https://owner.test','management_commercial_key':'v'*32}.items():
        object.__setattr__(c.app.state.settings,k,v)
    requests=[]
    def owner(request):
        requests.append(request.url.path)
        assert request.headers['x-management-actor']=='admin:'+uid
        if request.method=='POST':
            return httpx.Response(200,json={'operation_id':op,'state':'queued','job_id':'owner-job'})
        return httpx.Response(200,json={'id':'owner-job','state':'committed','account_id':'account-fixture',
                                        'ticket':'never','error':''})
    c.app.state.management_transport=httpx.MockTransport(owner)
    op=uuid4().hex
    operation=dict(operation_id=op,resource='accounts',target='',action='import',reason='fixture',version='',
                   values=dict(slot_id='fixture',tier='plus',session_token='synthetic'))
    assert post(c,'/api/manage/skill/commercial-pool/operations',operation).json()['state']=='queued'
    result=c.get('/api/manage/commercial-pool/operations/'+op).json()['outcome']
    assert result['owner_job']=={'state':'committed','account_id':'account-fixture','error':''}
    assert requests==['/internal/manage/v1/skill/operations','/internal/manage/v1/jobs/imports/owner-job']


def test_qa_scope_audit_and_projection(scoped,monkeypatch):
    c, _, uid = scoped
    run=str(uuid4())
    broker=AsyncMock(return_value={'result':{'run_id':run,'state':'offered','ticket':'never'}})
    monkeypatch.setattr(qa_management,'call_runner',broker)
    path=f'/api/manage/skill/qa-seat/{run}/open'
    assert post(c,path,{'account_id':'pool-account','instance_id':'other'}).status_code==422
    assert c.post(path,json={'account_id':'pool-account'},headers={'x-chatshare-ops-reader':'b'*43}).status_code==403
    assert post(c,path,{'account_id':'pool-account'}).json()=={'run_id':run,'state':'offered'}
    broker.assert_awaited_once_with(dict(op='open',actor='admin:'+uid,run_id=run,account_id='pool-account'))
    assert c.app.state.service.db.one("SELECT actor FROM audit WHERE object_id=?",(run,))['actor']=='admin:'+uid


def test_unknown_write_is_never_redispatched_and_owner_recovers(scoped):
    c, _, uid = scoped
    for k,v in {'management_commercial_url':'https://owner.test','management_commercial_key':'v'*32}.items():
        object.__setattr__(c.app.state.settings,k,v)
    op=uuid4().hex
    write_path='/api/manage/skill/commercial-pool/operations'
    data=dict(operation_id=op,resource='accounts',target='fixture',action='note',
              reason='fixture',version='a'*64,values={'note':'new'})
    calls=[]
    def owner(request):
        calls.append(request.method)
        assert request.headers['x-management-actor']=='admin:'+uid
        if request.method=='POST':
            raise httpx.ReadTimeout('fixture',request=request)
        return httpx.Response(200,json={'operation_id':op,'state':'applied','resource':'accounts',
                                        'target':'fixture','action':'note'})
    c.app.state.management_transport=httpx.MockTransport(owner)
    assert post(c,write_path,data).status_code==503
    assert post(c,write_path,data).status_code==503
    assert calls==['POST']
    path='/api/manage/commercial-pool/operations/'+op
    assert c.get(path).json()['state']=='applied'
    assert c.get(path).json()['state']=='applied'
    assert calls==['POST','GET']


def test_public_skill_route_requires_own_write_key(scoped):
    c, _, _ = scoped
    settings=c.app.state.settings
    for k,v in {'management_public_url':'https://owner.test','management_public_key':'p'*32,
                'management_public_read_key':'r'*32}.items():
        object.__setattr__(settings,k,v)
    data=dict(operation_id=uuid4().hex,resource='accounts',target='fixture',action='note',
              reason='fixture',version='a'*64,values={'note':'new'})
    path='/api/manage/skill/public-pool/operations'
    assert post(c,path,data).json()['error']=='management_public_writer_not_configured'
    object.__setattr__(settings,'management_public_write_key','s'*32)
    def owner(request):
        assert request.headers['x-management-key']=='s'*32
        assert request.url.path=='/internal/manage/v1/skill/operations'
        return httpx.Response(200,json={'operation_id':data['operation_id'],'state':'applied'})
    c.app.state.management_transport=httpx.MockTransport(owner)
    assert post(c,path,data).json()['state']=='applied'
