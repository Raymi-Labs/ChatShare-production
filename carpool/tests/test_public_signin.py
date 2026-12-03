import hashlib
import hmac
import secrets
from urllib.parse import parse_qs, urlsplit

from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import clock
from carpool import public_benefit as pb
from carpool import public_directory as directory
from carpool import public_signin as signin
from tests.conftest import add_public_account as add_account

PUBLIC='https://public.test'
COMMERCIAL='https://commercial.test'
KEY='synthetic-signin-only-key-000000000000'
ENTRY={'x-carpool-key':'test'}


def fields(state,subject,expiry,registered=None):
    message=f'chatshare-public-signin:v1\n{PUBLIC}\n{state}\n{subject}\n{expiry}'
    extra={}
    if registered is not None:
        extra={'registered':str(registered)}
        message=message.replace('signin:v1','signin:v2',1)+'\n'+str(registered)
    return dict(state=state,subject=subject,expires=str(expiry),
                signature=hmac.new(KEY.encode(),message.encode(),hashlib.sha256).hexdigest(),**extra)


def query(response,key):
    return parse_qs(urlsplit(response.headers['location']).query)[key][0]


async def login(client,subject,at):
    state=query(await client.get('/auth/start'),'state')
    form=fields(state,subject,at+120)
    assert (await client.post('/auth/callback',data=form,headers={'origin':COMMERCIAL})).status_code==303
    return form


async def test_public_requires_commercial_login_and_binds_tickets_to_session(db,at):
    with clock.frozen(at):
        add_account(db,'a')
        db.write_now(directory.register_on)
        browser=db.write_now(lambda c:pb.create_visitor_on(c,at))
        prior=db.write_now(lambda c:directory.acquire_on(c,browser,1,at,8))
    old_ticket=db.write_now(lambda c:pb.issue_on(c,browser,prior.lease_id,at))
    old_used=db.write_now(lambda c:pb.issue_on(c,browser,prior.lease_id,at))
    old_grant=db.write_now(lambda c:pb.consume_on(c,old_used,at))
    app=build(db,origin=PUBLIC,mirror_origin='https://mirror.test',entry_key='test',commercial_origin=COMMERCIAL,signin_key=KEY)
    transport=ASGITransport(app=app)
    same={'origin':PUBLIC}
    with clock.frozen(at):
        async with AsyncClient(transport=transport,base_url=PUBLIC) as one, AsyncClient(transport=transport,base_url=PUBLIC) as two:
            one.cookies.set(pb.COOKIE,browser)
            assert '登录或注册' in (await one.get('/')).text
            assert (await one.post('/identity',headers=same)).status_code==401
            assert (await one.post('/enter/account/1',headers=same)).status_code==401
            assert (await one.post('/internal/entry/consume',json={'ticket':old_ticket},headers=ENTRY)).status_code==403
            old_binding=dict(grant_id=old_used,account_id='a',seat=old_grant.seat,binding_id=old_grant.binding_id)
            assert (await one.post('/internal/entry/validate',json=old_binding,headers=ENTRY)).status_code==403
            form=await login(one,'test-user',at)
            one.cookies.set(signin.STATE_COOKIE,form['state'])
            assert (await one.post('/auth/callback',data=form,headers={'origin':COMMERCIAL})).status_code==403
            assert 'data-authenticated-entry' in (await one.get('/')).text
            first=query(await one.post('/enter/account/1',headers=same),'t')
            grant=(await one.post('/internal/entry/consume',json={'ticket':first},headers=ENTRY)).json()
            valid=dict(grant_id=first,account_id='a',seat=grant['seat'],binding_id=grant['binding_id'])
            assert (await one.post('/internal/entry/validate',json=valid,headers=ENTRY)).status_code==200
            await login(two,'test-user',at)
            second=query(await two.post('/enter/account/1',headers=same),'t')
            assert second!=first
            assert db.read_now(lambda c:c.execute('select count(*) from pb_leases where released_at is null').fetchone()[0])==1
            assert (await one.post('/auth/signout',headers=same)).status_code==303
            assert (await one.post('/internal/entry/validate',json=valid,headers=ENTRY)).status_code==403
            assert (await one.post('/internal/entry/activity',json=valid,headers=ENTRY)).status_code==403
            await login(two,'test-user',at)
            assert (await two.post('/internal/entry/consume',json={'ticket':second},headers=ENTRY)).status_code==403
            await login(one,'different-user',at)
            third=query(await one.post('/enter/account/1',headers=same),'t')
            grant2=(await one.post('/internal/entry/consume',json={'ticket':third},headers=ENTRY)).json()
            assert grant2['seat']!=grant['seat']


async def test_callback_checks_origin_browser_state_signature_and_expiry(db,at):
    app=build(db,origin=PUBLIC,mirror_origin='https://mirror.test',entry_key='test',commercial_origin=COMMERCIAL,signin_key=KEY)
    with clock.frozen(at):
        async with AsyncClient(transport=ASGITransport(app=app),base_url=PUBLIC) as client:
            state=query(await client.get('/auth/start'),'state')
            form=fields(state,'test-user',at+120)
            for data,origin in ((form,'https://other.test'),(dict(form,subject='substitute'),COMMERCIAL),
                                (fields(secrets.token_urlsafe(32),'test-user',at+120),COMMERCIAL),
                                (fields(state,'test-user',at),COMMERCIAL)):
                assert (await client.post('/auth/callback',data=data,headers={'origin':origin})).status_code==403
            assert db.read_now(lambda c:c.execute('select count(*) from pb_signin_accounts').fetchone()[0])==0


async def test_callback_uses_external_audience_with_legacy_service_origin(db,at):
    app=build(db,origin=COMMERCIAL,mirror_origin='https://mirror.test',entry_key='test',
              commercial_origin=COMMERCIAL,signin_key=KEY,signin_public_origin=PUBLIC)
    with clock.frozen(at):
        async with AsyncClient(transport=ASGITransport(app=app),base_url=PUBLIC) as client:
            await login(client,'legacy-origin-test-user',at)
            assert '退出公益站' in (await client.get('/')).text
            response=await client.post('/auth/signout',headers={'origin':COMMERCIAL},follow_redirects=False)
            assert response.status_code==303
            assert '登录或注册' in (await client.get('/')).text


async def test_permanent_subject_ban_cancels_only_target_and_blocks_new_callback(db,at,monkeypatch):
    import sqlite3
    monkeypatch.setenv('CHATSHARE_MANAGEMENT_KEY',KEY)
    with clock.frozen(at):
        add_account(db,'a')
        app=build(db,origin=PUBLIC,mirror_origin='https://mirror.test',entry_key='test',commercial_origin=COMMERCIAL,signin_key=KEY)
        transport=ASGITransport(app=app)
        async with AsyncClient(transport=transport,base_url=PUBLIC) as one, AsyncClient(transport=transport,base_url=PUBLIC) as two:
            for client,subject in ((one,'target'),(two,'unaffected')):
                await login(client,subject,at)
                await client.get('/')
            t=query(await one.post('/enter/account/1',headers={'origin':PUBLIC}),'t')
            grant=(await one.post('/internal/entry/consume',json={'ticket':t},headers=ENTRY)).json()
            t2=query(await two.post('/enter/account/1',headers={'origin':PUBLIC}),'t')
            headers={'x-management-key':KEY,'x-management-owner':'public','x-management-actor':'admin:test'}
            path='/internal/manage/v1/users/target/ban'
            body={'operation_id':'test-ban-public-001','reason':'synthetic test'}
            assert (await two.post(path,json=body)).status_code==403
            db.write_now(lambda c:pb.start_task_on(c,c.execute(
                'SELECT lease_id FROM pb_tickets WHERE ticket_hash=?',(pb._digest(t),)).fetchone()[0],
                'target-task','chat',at))
            assert (await two.post(path,json=body,headers=headers)).json()=={'banned':True,'released':1}
            assert (await two.post(path,json=body,headers=headers)).json()=={'banned':True,'released':0}
            valid={key:grant[key] for key in ('grant_id','account_id','seat','binding_id')}
            assert (await one.post('/internal/entry/validate',json=valid,headers=ENTRY)).status_code==403
            assert (await two.post('/internal/entry/consume',json={'ticket':t2},headers=ENTRY)).status_code==200
            state=query(await one.get('/auth/start'),'state')
            assert (await one.post('/auth/callback',data=fields(state,'target',at+120),headers={'origin':COMMERCIAL})).status_code==403
            assert db.read_now(lambda c:c.execute("SELECT state FROM pb_tasks WHERE task_id='target-task'").fetchone()[0])=='cancelled'
            with sqlite3.connect(db.path.with_name('audit.sqlite3')) as audit:
                assert audit.execute("SELECT COUNT(*) FROM audit_log WHERE action='admin.action' AND object_id='target'").fetchone()[0]==1
                assert audit.execute("SELECT COUNT(*) FROM audit_log WHERE action='admin.action' AND object_id='target-task'").fetchone()[0]==1


async def test_quota_pending_refund_concurrency_and_hard_end(db,at):
    with clock.frozen(at):
        add_account(db,'a',tier='plus')
        add_account(db,'b',tier='pro')
        db.write_now(directory.register_on)
    app=build(db,origin=PUBLIC,mirror_origin='https://mirror.test',entry_key='test',
              commercial_origin=COMMERCIAL,signin_key=KEY,quota_epoch=at-10)
    transport=ASGITransport(app=app)
    same={'origin':PUBLIC}
    with clock.frozen(at):
        async with AsyncClient(transport=transport,base_url=PUBLIC) as c, AsyncClient(transport=transport,base_url=PUBLIC) as device:
            for client in (c,device):
                state=query(await client.get('/auth/start'),'state')
                form=fields(state,'new-user',at+120,registered=at-5)
                assert (await client.post('/auth/callback',data=form,headers={'origin':COMMERCIAL})).status_code==303
            html=(await c.get('/')).text
            assert '进入并开始计时' in html and '本次最多 40 分钟' in html
            assert 'href="/quota-rules"' in html and '新手体验期</th>' not in html
            rules=(await c.get('/quota-rules')).text
            assert '新手体验期</th>' in rules and '首次成功进入后生效' in rules and '返回公益席位' in rules
            t=query(await c.post('/enter/account/2',headers=same),'t')
            assert (await device.post('/enter/account/1',headers=same)).status_code==403
            def row(q):
                return db.read_now(lambda db:db.execute(q).fetchone())
            assert row('SELECT started_at FROM pb_quota_leases')[0] is None
            async def redeem(ticket):
                return (await c.post('/internal/entry/consume',json={'ticket':ticket},headers=ENTRY)).json()
            fields_needed=('grant_id','account_id','seat','binding_id')
            first={k:v for k,v in (await redeem(t)).items() if k in fields_needed}
            assert (await c.post('/internal/entry/document?success=false',json=first,headers=ENTRY)).json()['recorded']
            assert row('SELECT refunded FROM pb_quota_leases')[0]==1
            assert row('SELECT first_entered_at FROM pb_quota_profiles')[0] is None
            t=query(await c.post('/enter/account/2',headers=same),'t')
            first={k:v for k,v in (await redeem(t)).items() if k in fields_needed}
            status=(await c.post('/internal/entry/activity',json=first,headers=ENTRY)).json()['quota']
            assert status['tier']=='pro' and status['seconds']==2400
            assert (await c.post('/internal/entry/document?success=true',json=first,headers=ENTRY)).json()['recorded']
            assert (await c.post('/internal/entry/document?success=false',json=first,headers=ENTRY)).json()['recorded']
            assert (await c.post('/internal/entry/validate',json=first,headers=ENTRY)).status_code==200
            task={**first,'task_id':'synthetic-task','kind':'chat'}
            lease=(await c.post('/internal/tasks/start',json=task,headers=ENTRY)).json()['lease_id']
            with clock.frozen(at+2280):
                assert (await c.post('/internal/tasks/start',json={**task,'task_id':'late-task'},headers=ENTRY)).status_code==403
                assert (await c.post('/internal/tasks/start',json=task,headers=ENTRY)).status_code==200
            with clock.frozen(at+2400):
                assert (await c.post('/internal/entry/validate',json=first,headers=ENTRY)).status_code==403
                db.write_now(lambda c:c.execute('UPDATE slot_snapshots SET last_synced_at=?',(at+2400,)))
                await c.get('/')
                assert (await c.get('/internal/tasks/control',params={'lease_id':lease},headers=ENTRY)).json()['interrupted']
                assert row("SELECT state FROM pb_tasks WHERE task_id='synthetic-task'")[0]=='cancelled'
                assert '个人额度不足' in (await c.get('/')).text
