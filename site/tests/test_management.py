import json
import asyncio
from tempfile import TemporaryDirectory
import httpx
import pytest
from unittest.mock import AsyncMock
from test_business_edges import env, register, post
from chatshare_site import management


def admin(env):
    c, mail, app = env
    register(c, mail)
    uid = c.get('/api/session').json()['user']['id']
    with app.state.service.db.transaction() as db:
        db.execute('UPDATE users SET is_admin=1 WHERE id=?', (uid,))
    return c, app


def test_auth_four_workspaces_and_unconfigured_service(env):
    c, mail, app = env
    assert c.get('/api/manage/catalog').status_code == 401
    register(c, mail)
    assert c.get('/api/manage/catalog').status_code == 403
    with app.state.service.db.transaction() as db:
        db.execute('UPDATE users SET is_admin=1')
    catalog = c.get('/api/manage/catalog').json()
    assert {s['id'] for s in catalog['sources']} == set(management.SOURCES)
    assert c.get('/manage').status_code == 200
    assert c.get('/api/manage/public-pool/data/accounts').status_code == 503
    assert c.get('/api/manage/public-business/data/accounts').status_code == 404
    assert c.get('/api/manage/commercial-pool/data/orders').status_code == 404
    assert c.get('/api/manage/commercial-business/data/sessions').status_code == 404


def test_product_edit_csrf_replay_and_version(env):
    c, app = admin(env)
    row = c.get('/api/manage/commercial-business/data/products').json()['rows'][0]
    data = dict(operation_id='operation-product-001', resource='products', target=row['_id'], action='toggle', reason='synthetic', version=row['_version'], values={'enabled': False})
    path = '/api/manage/commercial-business/operations'
    assert c.post(path, json=data).status_code == 403
    first = post(c, path, data)
    assert first.status_code == 200
    assert post(c, path, data).json() == first.json()
    assert post(c, path, {**data, 'values': {'enabled': True}}).status_code == 409
    assert post(c, path, {**data, 'operation_id': 'operation-product-002'}).status_code == 409
    assert app.state.service.db.one('SELECT enabled FROM products WHERE product_id=?', (row['_id'],))['enabled'] == 0
    assert len(app.state.service.db.query('SELECT * FROM admin_operations')) == 1


def test_query_secret_projection_and_no_sql(env):
    c, app = admin(env)
    data = c.get('/api/manage/commercial-business/data/customers').json()
    assert data['total'] == 1
    assert 'password_hash' not in json.dumps(data)
    assert c.get('/api/manage/commercial-business/data/customers', params={'q': "%' OR 1=1 --"}).json()['total'] == 0
    assert c.get('/api/manage/commercial-business/data/customers?page=0').status_code == 422
    assert c.get('/api/manage/commercial-business/data/customers?page=2').json()['rows'] == []


def test_support_case_is_admin_only_audited_and_not_arbitrary_query(env, monkeypatch):
    from chatshare_site import support_case
    path='/api/manage/support-case'
    c, mail, app = env
    broker = AsyncMock(return_value={'sources':{'orders':{'status':'no_match_in_scope','rows':[]}}})
    monkeypatch.setattr(support_case,'lookup',broker)
    assert post(c,path,{'key':'case-fixture'}).status_code==401
    register(c,mail)
    assert post(c,path,{'key':'case-fixture'}).status_code==403
    with app.state.service.db.transaction() as db:
        db.execute('UPDATE users SET is_admin=1')
    assert c.post(path,json={'key':'case-fixture'}).status_code==403
    assert post(c,path,{'key':'case-fixture','sql':'SELECT 1'}).status_code==422
    assert post(c,path,{'key':'case-fixture','hours':337}).status_code==422
    broker.assert_not_called()
    response = post(c,path,{'key':'case-fixture'})
    assert response.status_code==200 and response.headers['cache-control']=='no-store'
    assert response.json()==broker.return_value
    broker.assert_awaited_once_with('case-fixture',72)
    row = app.state.service.db.one("SELECT * FROM audit WHERE action='management.support_case'")
    assert row and 'case-fixture' not in str(row)


def test_public_connector_read_key_never_forwards_a_mutation(env):
    c, app = admin(env)
    object.__setattr__(app.state.settings,'management_public_url','https://public-owner.test')
    object.__setattr__(app.state.settings,'management_public_read_key','fixture-read-'*4)
    calls=[]
    def handler(request):
        calls.append(request)
        assert request.method=='GET'
        assert request.headers['x-management-key']=='fixture-read-'*4
        return httpx.Response(200,json={'rows':[],'total':0})
    app.state.management_transport=httpx.MockTransport(handler)
    sources=c.get('/api/manage/catalog').json()['sources']
    assert next(x for x in sources if x['id']=='public-pool')['configured']
    assert c.get('/api/manage/public-pool/data/health').status_code==200
    assert post(c,'/api/manage/public-pool/accounts/account-fixture/health-probe',{}).status_code==503
    assert len(calls)==1


@pytest.mark.asyncio
async def test_support_case_real_socket_is_bounded_and_fail_closed(monkeypatch):
    from chatshare_site import support_case
    from chatshare_site.service import BusinessError
    responses = iter((b'{"result":{"sources":{"logs":{"status":"no_match_in_scope","rows":[]}}}}\n',
                      b'{"error":"private exception"}\n'))
    async def handle(reader,writer):
        try:
            assert json.loads(await reader.readline()) == {'op':'support_case','key':'case-fixture','hours':12}
            writer.write(next(responses))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
    with TemporaryDirectory(dir='/tmp') as directory:
        path=directory+'/case.sock'
        monkeypatch.setattr(support_case,'SOCKET',path)
        async with await asyncio.start_unix_server(handle,path):
            assert (await support_case.lookup('case-fixture',12))['sources']['logs']['rows']==[]
            with pytest.raises(BusinessError,match='support_case_unavailable'):
                await support_case.lookup('case-fixture',12)


def test_manual_probe_only_routes_admin_csrf_requests_to_owner(env):
    c, app = admin(env)
    for owner in ('public','commercial'):
        object.__setattr__(app.state.settings, f'management_{owner}_url', f'https://{owner}-owner.test')
        object.__setattr__(app.state.settings, f'management_{owner}_key', 'synthetic-key-' * 4)
    calls = []
    def handler(request):
        owner = request.headers['x-management-owner']
        calls.append(owner)
        assert request.url.host == f'{owner}-owner.test'
        assert request.headers['x-management-actor'].startswith('admin:')
        assert request.url.path == '/internal/manage/v1/accounts/account-a/health-probe'
        return httpx.Response(200,json={'account_id':'account-a','state':'ok','probe_status':'observed',
                                        'checked_at':42,'session_token':'not exposed'})
    app.state.management_transport = httpx.MockTransport(handler)
    for owner in ('public','commercial'):
        path=f'/api/manage/{owner}-pool/accounts/account-a/health-probe'
        assert c.post(path,json={}).status_code == 403
        assert post(c,path,{'proxy':'not accepted'}).status_code == 422
        assert post(c,path,{}).json() == dict(account_id='account-a',state='ok',probe_status='observed',checked_at=42)
    assert calls == ['public','commercial']


def test_exact_operation_status_is_bound_to_actor_and_source(env):
    c, app = admin(env)
    uid = c.get('/api/session').json()['user']['id']
    path = '/api/manage/commercial-pool/operations/operation-test-status-123'
    with app.state.service.db.transaction() as db:
        management.journal(db, 'admin:'+uid, 'commercial-pool',
                           dict(operation_id='operation-test-status-123', resource='accounts',
                                target='fixture-account', action='repair', reason='fixture',
                                values={}, version='fixture'), 42)
        management.finish(db, 'operation-test-status-123',
                          {'state':'queued','job_id':'fixture-job','ticket':'never-display'}, 43)
    response = c.get(path)
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert response.json()['state'] == 'queued'
    assert response.json()['outcome'] == {'job_id':'fixture-job','owner_job_unavailable':True}
    assert c.get(path.replace('commercial-pool', 'public-pool')).status_code == 404
    with app.state.service.db.transaction() as db:
        db.execute("UPDATE admin_operations SET actor='admin:someone-else'")
    assert c.get(path).status_code == 404
    with app.state.service.db.transaction() as db:
        db.execute("UPDATE users SET is_admin=0")
    assert c.get(path).status_code == 403


def test_remote_timeout_audit_never_stores_st(env):
    c, app = admin(env)
    object.__setattr__(app.state.settings, 'management_public_url', 'https://public-owner.test')
    object.__setattr__(app.state.settings, 'management_public_key', 'synthetic-key-' * 4)
    def fail(request):
        assert request.headers['x-management-actor'].startswith('admin:')
        assert str(request.url) == 'https://public-owner.test/internal/manage/v1/operations'
        raise httpx.ReadTimeout('synthetic', request=request)
    app.state.management_transport = httpx.MockTransport(fail)
    data = dict(operation_id='operation-import-001', resource='accounts', target='', action='import', reason='synthetic', version='', values={'session_token': 'SYNTHETIC_PRIVATE_SESSION'})
    response = post(c, '/api/manage/public-pool/operations', data)
    assert response.status_code == 503
    assert response.json()['error'] == 'management_result_unknown'
    rows = app.state.service.db.query('SELECT * FROM admin_operations')
    assert rows[0]['state'] == 'unknown'
    assert 'SYNTHETIC_PRIVATE_SESSION' not in json.dumps(rows)
    app.state.management_transport = httpx.MockTransport(lambda r: httpx.Response(200, json={'operation_id': data['operation_id'], 'state': 'queued', 'job_id': 'synthetic-job'}))
    assert post(c, '/api/manage/public-pool/operations', data).json()['state'] == 'queued'
    assert len(app.state.service.db.query('SELECT * FROM admin_operations')) == 1


def test_compensation_uses_existing_domain_idempotency(env):
    c, app = admin(env)
    uid = c.get('/api/session').json()['user']['id']
    from test_compensation import Mirror
    remote = Mirror()
    app.state.service.mirror = remote
    with app.state.service.db.transaction() as db:
        db.execute('INSERT INTO entitlements VALUES (?,?,?,?,?,?,?,?,?,?)', ('entitlement-test', uid, 'grant-test', 'plus', 'shared_3', 1900001000, 1900087400, 'test', 'active', 1900000000))
    row = c.get('/api/manage/commercial-business/data/entitlements').json()['rows'][0]
    data = dict(operation_id='compensation-operation-01', resource='entitlements', target=row['_id'], action='compensate', reason='synthetic', version=row['_version'], values={'seconds':3600, 'expected_expires_at':row['expires_at']})
    path = '/api/manage/commercial-business/operations'
    assert post(c, path, data).status_code == 200
    assert post(c, path, data).status_code == 200
    assert remote.extensions == 1
    assert app.state.service.db.one('SELECT expires_at FROM entitlements')['expires_at'] == 1900004600


def test_ban_disables_login_and_retries_same_operation_until_owners_confirm(env):
    from fastapi.testclient import TestClient
    from chatshare_site.security import password_hash
    c,app=admin(env)
    service=app.state.service
    target='ban-synthetic-user'
    with service.db.transaction() as db:
        db.execute('INSERT INTO users(id,email,password_hash,verified_at,created_at) VALUES (?,?,?,1,1)',
                   (target,'banned@example.test',password_hash('password123')))
        db.execute('INSERT INTO entitlements VALUES (?,?,?,?,?,?,?,?,?,?)',
                   ('ban-test-entitlement',target,'ban-test-grant','pro','shared_3',1900001000,1900087400,'test','active',1900000000))
    object.__setattr__(app.state.settings,'management_public_url','https://public-owner.test')
    object.__setattr__(app.state.settings,'management_public_key','synthetic-key-'*4)
    calls=[]
    class Mirror:
        async def reserve(self,*args):
            return {'reservation_id':'fixture-reservation','reserved_until':1900000900}
        async def ban_subject(self,subject,reference):
            assert (subject,reference)==(target,'operation-ban-test-001')
            calls.append('commercial')
            return {'banned':True}
    service.mirror=Mirror()
    def public(request):
        assert request.url.path.endswith('/users/'+target+'/ban')
        calls.append('public')
        return httpx.Response(503) if calls.count('public')==1 else httpx.Response(200,json={'banned':True})
    app.state.management_transport=httpx.MockTransport(public)
    client=TestClient(app)
    login=dict(email='banned@example.test',password='password123')
    assert post(client,'/api/auth/login',login).status_code==200
    order_response=post(client,'/api/orders',{'product_id':'plus-shared_5-month','request_key':'before-ban-order-test'})
    assert order_response.status_code==200
    order=order_response.json()['order']
    row=c.get('/api/manage/commercial-business/data/customers',params={'q':target}).json()['rows'][0]
    path='/api/manage/commercial-business/operations'
    data=dict(operation_id='operation-ban-test-001',resource='customers',target=target,action='ban',reason='synthetic',version=row['_version'],values={})
    assert post(client,path,data).status_code==403
    assert c.post(path,json=data).status_code==403
    assert post(c,path,data).json()['error']=='ban_partial_retry_same_operation'
    assert client.get('/api/session').json()['user'] is None
    assert post(client,'/api/auth/login',login).status_code==401
    assert service.db.one('SELECT state FROM admin_operations WHERE operation_id=?',(data['operation_id'],))['state']=='unknown'
    with service.db.transaction() as db:
        db.execute('UPDATE admin_operations SET updated_at=? WHERE operation_id=?',
                   (service.clock()-61,data['operation_id']))
    c.portal.call(app.state.retry_customer_bans)
    result=post(c,path,data).json()
    assert result['state']=='applied' and result['public_confirmed'] and result['commercial_confirmed']
    assert post(c,path,data).json()==result
    assert calls.count('public')==calls.count('commercial')==2
    assert service.db.one('SELECT status FROM entitlements WHERE user_id=?',(target,))['status']=='revoked'
    service.record_payment(order['id'],'synthetic-late-receipt',order['price_cents'],'epay')
    assert service.db.one('SELECT status,error_code FROM orders WHERE id=?',(order['id'],))=={
        'status':'paid_pending','error_code':'customer_banned'}
    assert c.portal.call(service.reconcile_pending)=={'processed':0}


def test_management_entry_offers_admin_login_for_anonymous_and_customer(env):
    c, mail, app = env
    for logged_in in (False, True):
        if logged_in:
            register(c, mail)
        response = c.get('/manage', follow_redirects=False)
        assert response.status_code == 303
        assert response.headers['location'] == '/login?next=%2Fmanage&admin=1'
        page = c.get(response.headers['location'])
        assert page.status_code == 200
        assert '登录管理后台' in page.text
        assert 'id="announcement-modal"' not in page.text
        assert '普通用户账号不能进入管理后台' in page.text
        assert c.get('/api/manage/catalog').status_code == (403 if logged_in else 401)


def test_ops_report_requires_admin_preserves_date_and_escapes_evidence(env,tmp_path):
    c, mail, app = env
    object.__setattr__(app.state.settings, 'ops_report_dir', str(tmp_path))
    day = '2026-11-13'
    path = '/manage/ops-report/'+day
    data = {'version':1,'day':day,'generated':day+' 08:00 EST','items':[
        {'code':'A01','priority':'urgent','title':'合成测试项','count':1,'action':'复测','evidence':['<script>not executable</script>']}],
        'unknown':['备份'],'facts':{'历史预占':'不占座'},'evidence':{}}
    (tmp_path/(day+'.json')).write_text(json.dumps(data))
    for logged_in in (False,True):
        if logged_in:
            register(c,mail)
        r=c.get(path,follow_redirects=False)
        assert r.status_code==303 and day in r.headers['location']
        assert 'not executable' not in r.text
    with app.state.service.db.transaction() as db:
        db.execute('UPDATE users SET is_admin=1')
    r=c.get(path)
    assert r.status_code==200 and r.headers['cache-control']=='no-store'
    assert '&lt;script&gt;not executable&lt;/script&gt;' in r.text
    assert '无法确认：备份' in r.text and '不占座' in r.text
    assert '运维日报' in c.get('/manage').text
    assert day in c.get('/manage/ops-report').text
    assert c.get('/manage/ops-report/2026-11-31').status_code==404
    assert c.get('/manage/ops-report/preview').status_code==404
    (tmp_path/'2026-11-14.json').symlink_to(tmp_path/(day+'.json'))
    assert c.get('/manage/ops-report/2026-11-14').status_code==404
    (tmp_path/(day+'.json')).write_bytes(b' '*300000)
    assert c.get(path).status_code==404


def test_live_pool_patrol_details_are_admin_only_and_exact(env,tmp_path):
    c, mail, app = env
    object.__setattr__(app.state.settings, 'ops_report_dir', str(tmp_path))
    key = 'CHK-patrol-166265'
    full = '/manage/ops-report/'+key
    data = {'version':1,'day':'2026-11-25','generated':'合成巡检','report_id':key,'items':[],
            'unknown':[],'facts':{'在役账号':'8/8'},'evidence':{}}
    (tmp_path/(key+'.json')).write_text(json.dumps(data))
    assert c.get(full,follow_redirects=False).status_code==303
    register(c,mail)
    assert c.get(full,follow_redirects=False).status_code==303
    with app.state.service.db.transaction() as db:
        db.execute('UPDATE users SET is_admin=1')
    reply=c.get(full)
    assert reply.status_code==200 and reply.headers['cache-control']=='no-store'
    assert key in reply.text and '合成巡检' in reply.text
    (tmp_path/'MAN-patrol-166265.json').write_text(json.dumps(data))
    assert c.get('/manage/ops-report/MAN-patrol-166265').status_code==404
