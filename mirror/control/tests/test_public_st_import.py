"""Approved PA01–05: real DB, synthetic secrets; no upstream traffic."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from httpx import ASGITransport, AsyncClient
from mirror_control import admins, clock, csrf
from mirror_control import public_st_import as st
from mirror_control import slot_observability as snapshots
from mirror_control.web import build

from tests.conftest import add_account
from tests.seed import seed_slot

TOKEN = 'synthetic-session-' + 'x' * 4500


def seed(db, at):
    for number, count in enumerate([4, 4, 3, 2], 1):
        slot = f'vm-plus-pool-{number}'
        seed_slot(db, at, slot)
        for i in range(count):
            aid = f'fixture-{number}-{i}'
            add_account(db, aid, at=at)
            db.write_now(lambda c: c.execute('UPDATE accounts SET slot_id=?,slot_webchat_id=? WHERE account_id=?', (slot, f'profile-{i}', aid)))
    db.write_now(lambda c: c.execute("UPDATE accounts SET status='paused' WHERE account_id='fixture-3-0'"))


def test_allocation_counts_paused_and_pending_and_deduplicates(db, at):
    seed(db, at)
    def submit(n):
        return db.write_now(lambda c: st.create_on(c, 'admin', 'sid', TOKEN, f'request-key-{n:024d}', at))
    with ThreadPoolExecutor(max_workers=4) as workers:
        rows = list(workers.map(submit, range(4)))
    assert sorted(r['slot_id'] for r in rows) == ['vm-plus-pool-1','vm-plus-pool-3','vm-plus-pool-4','vm-plus-pool-4']
    assert len({(r['slot_id'], r['profile_id']) for r in rows}) == 4
    again = submit(0)
    assert again['id'] == rows[0]['id']
    assert TOKEN not in json.dumps(rows)
    assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM accounts').fetchone()[0]) == 13
    assert TOKEN not in db.read_now(lambda c: str(c.execute('SELECT * FROM audit_events').fetchall()))


def test_invalid_or_unavailable_does_not_allocate(db, at):
    seed(db, at)
    for bad in ['', 'abc\nsecret', 'a;secret', 'x'*70000]:
        with pytest.raises(ValueError, match='session_invalid'):
            db.write_now(lambda c: st.create_on(c, 'admin', 'sid', bad, 'q'*32, at))
    db.write_now(lambda c:c.execute("UPDATE egress SET state='paused'"))
    with pytest.raises(ValueError, match='slot_unavailable'):
        db.write_now(lambda c: st.create_on(c,'admin','sid',TOKEN,'r'*32,at))
    assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM chrome_imports').fetchone()[0]) == 0


def test_profiles_survive_snapshot_refresh(db, at):
    seed(db, at)
    row=db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'s'*32,at))
    seed_slot(db, at+1, row['slot_id'])
    slot=db.read_now(lambda c:snapshots.get_on(c,row['slot_id'],at+1))
    assert row['profile_id'] in {m['id'] for m in slot['pool_members']}


@pytest.mark.parametrize('as_json', [False, True])
async def test_route_auth_csrf_secret_and_job_visibility(db, at, as_json):
    with clock.frozen(at):
        seed(db,at)
        db.write_now(lambda c:admins.create_on(c,'operator','synthetic-password'))
        app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            path='/admin/imports'
            assert (await client.post(path,data={})).status_code==401
            headers={'origin':'https://public.test'}
            await client.post('/admin/login',headers=headers,data={'username':'operator','password':'synthetic-password'})
            payload = json.dumps({'sessionToken': TOKEN, 'accessToken': 'must-not-persist', 'user': {'email': 'private@example.test'}}) if as_json else TOKEN
            data={'session_token':payload,'request_key':'r'*32}
            assert (await client.post(path,headers=headers,data=data)).status_code==403
            data['csrf_token']=csrf.token_for(client.cookies[admins.COOKIE])
            response=await client.post(path,headers=headers,data=data)
            assert response.status_code==303
            assert TOKEN not in response.text and TOKEN not in str(response.headers)
            page=await client.get(response.headers['location'])
            assert page.status_code==200 and TOKEN not in page.text
            assert 'vm-plus-pool-4' in page.text
            assert 'no-store' in page.headers['cache-control']
            bundles = db.read_now(lambda c: [r[0] for r in c.execute('SELECT bundle_json FROM chrome_imports')])
            assert len(bundles) == 1 and json.loads(bundles[0])['session_token'] == TOKEN
            assert 'must-not-persist' not in str(bundles) and 'private@example.test' not in str(bundles)


@pytest.mark.parametrize('staged', [False, True])
def test_worker_verified_commit_duplicate_and_failure_cleanup(db, at, monkeypatch, staged):
    import mirror.import_validation
    from mirror_control import chrome_transport, chrome_worker

    from tests.seed import bundle
    seed(db, at)
    monkeypatch.setattr(chrome_transport, 'route', lambda *a:{'base_url':'http://runtime.internal:8793','timezone':'America/New_York'})
    calls=[]
    async def request(route,method,path,data):
        calls.append(path)
        return {'ok':True} if path.endswith('/discard') else bundle()
    monkeypatch.setattr(chrome_transport,'request',request)
    async def validate(b,p,j,*args,**kwargs):
        return {'identity':{'account_id':'new-fixture','email':'fixture@example.test','plan':'plus'},'profile':p,'jar':j,'exit_ip':'192.0.2.8'}
    monkeypatch.setattr(mirror.import_validation,'validate',validate)
    with clock.frozen(at):
        options = dict(slot_id='vm-plus-pool-4', staged=True) if staged else {}
        kind = 'chrome.staged' if staged else 'chrome.st'
        row=db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'t'*32,at,**options))
        if staged:
            assert db.write_now(lambda c:snapshots.claim_on(c,at,kinds=('chrome.st',))) is None
        job=db.write_now(lambda c:snapshots.claim_on(c,at,kinds=(kind,)))
        chrome_worker.execute(db,{},job)
        result=db.read_now(lambda c:dict(c.execute('SELECT * FROM chrome_imports WHERE id=?',(row['id'],)).fetchone()))
        assert result['state']=='committed' and result['bundle_json']==result['verified_json']==''
        assert db.read_now(lambda c:c.execute('SELECT slot_id FROM accounts WHERE account_id=?',('new-fixture',)).fetchone()[0])=='vm-plus-pool-4'
        assert db.read_now(lambda c:c.execute("SELECT purpose FROM accounts WHERE account_id='new-fixture'").fetchone()[0]) == ('off' if staged else 'paid')
        again=db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'u'*32,at,**options))
        job=db.write_now(lambda c:snapshots.claim_on(c,at,kinds=(kind,)))
        chrome_worker.execute(db,{},job)
        result=db.read_now(lambda c:dict(c.execute('SELECT * FROM chrome_imports WHERE id=?',(again['id'],)).fetchone()))
        assert result['state']=='failed' and result['error']=='account_exists' and result['bundle_json']==''
        job=db.write_now(lambda c:snapshots.claim_on(c,at,kinds=('chrome.close',)))
        chrome_worker.execute(db,{},job)
        assert any(p.endswith('/discard') for p in calls)
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM public_chrome_profiles WHERE profile_id=?',(again['profile_id'],)).fetchone()[0])==0
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM accounts').fetchone()[0])==14


def test_long_st_uses_native_cookie_chunks(monkeypatch):
    import importlib.util
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'runtime'))
    spec=importlib.util.spec_from_file_location('session_import',Path(__file__).resolve().parents[1]/'runtime/session_import.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    cookies=module.cookies_for(TOKEN)
    assert len(cookies)==2 and ''.join(c['value'] for c in cookies)==TOKEN
    assert [c['name'] for c in cookies]==[module.NAME+'.0',module.NAME+'.1']
    assert all(c['secure'] and c['httpOnly'] and len(c['value'])<=3933 for c in cookies)
    with pytest.raises(ValueError):module.cookies_for('bad\nsecret')


def test_update_requires_paused_and_retains_original_profile(db,at):
    seed(db,at)
    with pytest.raises(ValueError,match='account_must_be_paused'):
        db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'v'*32,at,'fixture-1-0'))
    row=db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'w'*32,at,'fixture-3-0'))
    assert row['slot_id']=='vm-plus-pool-3' and row['profile_id']!='profile-0'
    assert db.read_now(lambda c:c.execute("SELECT slot_webchat_id FROM accounts WHERE account_id='fixture-3-0'").fetchone()[0])=='profile-0'

async def test_rejected_input_has_safe_reason_and_trace(db, at):
    from mirror_control.observability.storage import store_for
    with clock.frozen(at):
        db.write_now(lambda c:admins.create_on(c,'operator','synthetic-password'))
        app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            headers={'origin':'https://public.test'}
            await client.post('/admin/login',headers=headers,data={'username':'operator','password':'synthetic-password'})
            secret='synthetic-private-marker'
            response=await client.post('/admin/imports',headers=headers,data={
                'session_token':'{"accessToken":"'+secret+'"}', 'request_key':'k'*32,
                'csrf_token':csrf.token_for(client.cookies[admins.COOKIE])})
            assert 'error=session_format' in response.headers['location']
            page=await client.get(response.headers['location'])
            assert '输入格式' in page.text and '诊断编号' in page.text
            assert secret not in page.text and secret not in str(response.headers)
            writer=store_for(db)
            writer.flush()
            rows=writer.db.read_now(lambda c:c.execute("SELECT error_class,request_id,detail,error_raw FROM log_events WHERE event='admin.action'").fetchall())
            assert len(rows)==1 and rows[0]['error_class']=='invalid_request' and rows[0]['error_raw']=='session_format' and rows[0]['request_id']
            assert secret not in str([tuple(r) for r in rows])

@pytest.mark.parametrize('value,reason', [
    ('', 'session_empty'), ('short', 'session_length'), ('x'*65537, 'session_length'),
    ('x'*20+'\n'+'y'*20, 'session_format'),
    ('sessionToken='+TOKEN+';', 'session_format'), (TOKEN, ''),
])
def test_input_reason_is_fixed_and_does_not_reveal_value(value, reason):
    assert st.input_error(value) == reason


async def test_fresh_import_navigates_error_page_before_capture_guard(monkeypatch):
    from contextlib import asynccontextmanager
    from pathlib import Path
    from types import SimpleNamespace
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'runtime'))
    import session_import as module
    events=[]
    class Page:
        async def goto(self,url,**kwargs):events.append(('navigate',url))
    class Context:
        pages=[Page()]
        async def cookies(self,*args):return [{'name':'oai-did','value':'synthetic'}]
        async def add_cookies(self,cookies):events.append(('cookies',len(cookies)))
    browser=SimpleNamespace(contexts=[Context()])
    async def connect(url):return browser
    @asynccontextmanager
    async def playwright():yield SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))
    async def guard(b,c):
        assert events[-1]==('navigate','https://chatgpt.com/')
        events.append(('guard',True))
    monkeypatch.setattr(module,'async_playwright',playwright)
    monkeypatch.setattr(module,'wait_for_target_page',guard)
    await module.inject(1234,'synthetic-token-'+'x'*40)
    assert events[-1]==('guard',True)


def test_explicit_move_commits_only_verified_identity_and_preserves_owner(db, at, monkeypatch):
    import mirror.import_validation
    from mirror_control import chrome_transport, chrome_worker

    from tests.seed import bundle
    seed(db, at)
    aid = 'fixture-3-0'
    before = db.read_now(lambda c: dict(c.execute('SELECT * FROM accounts WHERE account_id=?', (aid,)).fetchone()))
    monkeypatch.setattr(chrome_transport, 'route', lambda *a: {'base_url':'http://runtime.internal:8793','timezone':'America/New_York'})
    async def request(*args): return bundle()
    monkeypatch.setattr(chrome_transport, 'request', request)
    identity = 'wrong-identity'
    async def validate(b,p,j,*args,**kwargs):
        return {'identity':{'account_id':identity,'email':'fixture@example.test','plan':'plus'},'profile':p,'jar':j,'exit_ip':'192.0.2.8'}
    monkeypatch.setattr(mirror.import_validation,'validate',validate)
    with clock.frozen(at):
        for index in range(2):
            row=db.write_now(lambda c: st.create_on(c,'admin','sid',TOKEN,str(index)*32,at,aid,slot_id='vm-plus-pool-4'))
            job=db.write_now(lambda c:snapshots.claim_on(c,at,kinds=('chrome.st',)))
            chrome_worker.execute(db,{},job)
            result=db.read_now(lambda c:dict(c.execute('SELECT * FROM chrome_imports WHERE id=?',(row['id'],)).fetchone()))
            account=db.read_now(lambda c:dict(c.execute('SELECT * FROM accounts WHERE account_id=?',(aid,)).fetchone()))
            if index==0:
                assert result['state']=='failed' and result['error']=='account_changed'
                assert account==before
                identity=aid
            else:
                assert result['state']=='committed'
                assert account['slot_id']=='vm-plus-pool-4' and account['slot_webchat_id']==row['profile_id']
                assert account['status']=='paused'
                assert account['account_id']==before['account_id']
                assert account['binding_revision']==before['binding_revision']+1
                assert account['serving_revision']==before['serving_revision']+1


def test_single_session_json_extracts_only_session_token():
    exported = json.dumps({'sessionToken': TOKEN, 'accessToken': 'must-not-use',
                           'user': {'email': 'synthetic@example.test'}}, indent=2)
    assert st.token_value(exported) == TOKEN
    assert st.input_error(exported) == ''


def test_restore_staged_only_accepts_archived_account_with_no_history(db, at):
    from tests.conftest import add_account
    seed(db, at)
    aid = add_account(db,'archived-unused',purpose='off',status='off',profile=False,credentials=False)
    with pytest.raises(ValueError,match='archived_account_has_history'):
        db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'b'*32,at,aid,
                                            slot_id='vm-plus-pool-4',staged=True))
    db.write_now(lambda c:c.execute("INSERT INTO pool_archive VALUES ('accounts',?,?)",(aid,at)))
    row = db.write_now(lambda c:st.create_on(c,'admin','sid',TOKEN,'c'*32,at,aid,
                                           slot_id='vm-plus-pool-4',staged=True))
    assert row['account_id']==aid
    assert db.write_now(lambda c:snapshots.claim_on(c,at,kinds=('chrome.staged',)))['kind']=='chrome.staged'


@pytest.mark.parametrize('value', [
    '[{"sessionToken":"'+TOKEN+'"}]',
    '{"sessionToken":"'+TOKEN+'","sessionToken":"'+TOKEN+'"}',
    json.dumps({'accessToken': TOKEN}), json.dumps({'sessionToken': [TOKEN]}),
    json.dumps({'sessionToken': TOKEN})+'\n'+json.dumps({'sessionToken': TOKEN}),
])
def test_session_json_ambiguous_or_missing_token_rejected(value):
    with pytest.raises(ValueError, match='session_invalid'):
        st.token_value(value)


@pytest.mark.parametrize('route,error', [
    ({'timezone': 'America/New_York', 'proxy_id': 'required-proxy'}, 'proxy_route_mismatch'),
    ({'timezone': 'Europe/London'}, 'timezone_route_mismatch'),
])
def test_st_route_conflict_fails_before_credentials_and_transport(db, at, monkeypatch, route, error):
    from mirror_control import chrome_transport, chrome_worker
    seed(db, at)
    monkeypatch.setattr(chrome_transport, 'route', lambda *a: route)
    async def forbidden(*a, **kw):
        pytest.fail('conflicting metadata must not reach Chrome')
    monkeypatch.setattr(chrome_transport, 'request', forbidden)
    with clock.frozen(at):
        row = db.write_now(lambda c: st.create_on(c, 'admin', 'sid', TOKEN, 'z'*32, at))
        db.write_now(lambda c: c.execute("UPDATE slot_snapshots SET proxy_id='' WHERE slot_id=?", (row['slot_id'],)))
        db.write_now(lambda c: c.execute("UPDATE chrome_imports SET bundle_json='invalid' WHERE id=?", (row['id'],)))
        job = db.write_now(lambda c: snapshots.claim_on(c, at, kinds=('chrome.st',)))
        chrome_worker.execute(db, {}, job)
        result = db.read_now(lambda c: dict(c.execute('SELECT state,error,bundle_json FROM chrome_imports WHERE id=?', (row['id'],)).fetchone()))
        assert result == {'state': 'failed', 'error': error, 'bundle_json': ''}


@pytest.mark.parametrize('proxy_id', [None, ''])
def test_static_upstream_does_not_require_proxy_id(proxy_id):
    from mirror_control.chrome_transport import require_slot_route
    require_slot_route({'timezone': 'America/New_York', 'proxy_id': proxy_id},
                       {'proxy_timezone': 'America/New_York', 'proxy_id': 'legacy'})
