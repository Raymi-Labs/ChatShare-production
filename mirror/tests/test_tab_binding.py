"""Tab expectations never grant access or follow a changed cookie."""
import time
from mirror import seats
from tests.final_harness import setup
from tests.conftest import ACCOUNT

async def test_old_tab_cannot_send_or_read_under_new_cookie(monkeypatch):
    from mirror import tab_binding
    pool, client, calls, _ = setup(monkeypatch, managed_sessions=True)
    key = seats.pass_key('')
    old = seats.Pass(ACCOUNT, 'A', 'b-1', 'old')
    new = seats.Pass(ACCOUNT, 'B', 'b-2', 'new')
    token, _ = seats.issue_pass(key, new.account_id, new.seat, time.time()+300,
                              binding_id=new.binding_id, grant_id=new.grant_id)
    try:
        for method, path in [('POST', '/backend-api/f/conversation'), ('GET', '/backend-api/conversations')]:
            answer = await client.request(method, path, headers={
                'cookie': seats.COOKIE+'='+token,
                tab_binding.HEADER: tab_binding.binding(key, old)})
            assert answer.status_code == 409
            assert answer.json()['error'] == 'seat_changed'
        answer = await client.post('/backend-api/f/conversation', headers={'cookie':seats.COOKIE+'='+token})
        assert answer.status_code == 409
        assert not calls
    finally:
        await client.aclose()
        await pool.aclose()


def test_binding_stable_for_reentry_but_distinct_for_account_seat_and_owner():
    from mirror import tab_binding
    key = seats.pass_key('')
    who = seats.Pass(ACCOUNT, 'A', 'b-1', 'grant')
    value = tab_binding.binding(key, who)
    assert len(value) == 32 and 'grant' not in value
    assert tab_binding.binding(key, seats.Pass(ACCOUNT, 'A', 'b-1', 'new-grant')) == value
    for other in [seats.Pass('other','A','b-1','grant'), seats.Pass(ACCOUNT,'B','b-1','grant'),
                  seats.Pass(ACCOUNT,'A','b-2','grant'), seats.Pass(ACCOUNT,'owner','b-1','grant')]:
        assert tab_binding.binding(key, other) != value

async def test_probe_accepts_current_binding_without_upstream_and_never_authenticates_by_header(monkeypatch):
    from mirror import tab_binding
    pool, client, calls, _ = setup(monkeypatch, managed_sessions=True)
    key = seats.pass_key('')
    who = seats.Pass(ACCOUNT, 'A')
    token, _ = seats.issue_pass(key, ACCOUNT, 'A', time.time()+300)
    headers = {'cookie':seats.COOKIE+'='+token, tab_binding.HEADER:tab_binding.binding(key,who)}
    try:
        answer=await client.get('/'+tab_binding.CHECK_PATH,headers=headers)
        assert answer.status_code == 204
        assert answer.headers['cache-control']=='no-store'
        assert not calls
        answer=await client.get('/'+tab_binding.CHECK_PATH,headers={tab_binding.HEADER:tab_binding.binding(key,who)})
        assert answer.status_code == 401
        answer=await client.get('/backend-api/conversations',headers={'cookie':seats.COOKIE+'='+token,'sec-fetch-dest':'empty'})
        assert answer.status_code == 409
        assert not calls
    finally:
        await client.aclose()
        await pool.aclose()


def test_guard_is_first_script_and_binding_never_goes_upstream():
    from mirror import app, tab_binding, rewrite
    from mirror.upstream import Gate
    from mirror.config import Settings
    who=seats.Pass(ACCOUNT,'A')
    snippet=tab_binding.tags(seats.pass_key(''),who)
    html=app._rewrite_body(b'<html><head><script>upstream()</script></head></html>', 'http://mirror.test', False, False, None, binding_snippet=snippet)
    assert html.index(b'data-binding') < html.index(b'upstream()')
    assert tab_binding.HEADER in rewrite.REQUEST_DROP
    gate=Gate(Settings(upstream_origin='https://chatgpt.com',proxy=None,cookies={},user_agent='test',originator=''))
    assert tab_binding.HEADER not in gate.public_headers({tab_binding.HEADER:'private-expectation'},'https://example.com')

async def test_websocket_reconnect_cannot_follow_changed_cookie(monkeypatch):
    from mirror import app, tab_binding
    from starlette.websockets import WebSocket
    pool, client, calls, _ = setup(monkeypatch, managed_sessions=True)
    key=seats.pass_key('');token,_=seats.issue_pass(key,ACCOUNT,'B',time.time()+300)
    sent=[]
    async def receive(): return {'type':'websocket.connect'}
    async def send(message): sent.append(message)
    try:
        scope={'type':'websocket','scheme':'ws','path':'/p1/ws/test','query_string':b'__cs_binding=old',
            'headers':[(b'host',b'mirror.test'),(b'origin',b'http://mirror.test'),(b'cookie',(seats.COOKIE+'='+token).encode())],
            'server':('mirror.test',80),'client':('127.0.0.1',1)}
        await app._relay_websocket(WebSocket(scope,receive,send),'p1/ws/test',pool,key)
        assert sent == [{'type':'websocket.close','code':4409,'reason':''}]
        assert not calls
    finally:
        await client.aclose();await pool.aclose()

async def test_legacy_document_is_upgrade_required_not_a_proven_identity_switch(monkeypatch):
    from mirror import tab_binding
    pool, client, calls, _ = setup(monkeypatch, managed_sessions=True)
    key = seats.pass_key('')
    token, _ = seats.issue_pass(key, ACCOUNT, 'A', time.time()+300)
    try:
        for method, path in [('POST', '/backend-api/f/conversation'),
                             ('GET', '/backend-api/conversations')]:
            answer = await client.request(method, path, headers={
                'cookie': seats.COOKIE+'='+token, 'sec-fetch-dest':'empty'})
            assert answer.status_code == 409
            assert answer.json()['error'] == 'document_upgrade_required'
            assert '刷新' in answer.json()['message']
            assert '已切换' not in answer.json()['message']
            assert answer.headers.get('x-chatshare-document-upgrade') == '1'
            assert 'x-chatshare-seat-changed' not in answer.headers
        assert not calls
    finally:
        await client.aclose(); await pool.aclose()

async def test_same_document_poll_after_cookie_renewal_keeps_binding(monkeypatch):
    from mirror import tab_binding
    pool, client, calls, _ = setup(monkeypatch, managed_sessions=True)
    key = seats.pass_key('')
    pool.ledger(ACCOUNT).bind('A', 'b-1')
    old = seats.Pass(ACCOUNT, 'A', 'b-1', 'old-grant')
    token, _ = seats.issue_pass(key, ACCOUNT, 'A', time.time()+3600,
                              binding_id='b-1', grant_id='renewed-grant')
    try:
        answer = await client.get('/'+tab_binding.CHECK_PATH, headers={
            'cookie': seats.COOKIE+'='+token,
            tab_binding.HEADER: tab_binding.binding(key, old)})
        assert answer.status_code == 204
        assert not calls
    finally:
        await client.aclose(); await pool.aclose()


async def test_activity_touch_requires_same_origin_and_binding(monkeypatch):
    from mirror import tab_binding
    pool, client, calls, _ = setup(monkeypatch, managed_sessions=True)
    key = seats.pass_key(''); who=seats.Pass(ACCOUNT,'A')
    token,_=seats.issue_pass(key,ACCOUNT,'A',time.time()+300)
    headers={'cookie':seats.COOKIE+'='+token,tab_binding.HEADER:tab_binding.binding(key,who)}
    try:
        for origin in ('', 'https://evil.test'):
            r=await client.post('/'+tab_binding.CHECK_PATH,headers={**headers,'origin':origin})
            assert r.status_code==403
        r=await client.post('/'+tab_binding.CHECK_PATH,headers={**headers,'origin':'http://mirror.test'})
        assert r.status_code==204
        r=await client.post('/'+tab_binding.CHECK_PATH,headers={**headers,'origin':'http://mirror.test',tab_binding.HEADER:'foreign'})
        assert r.status_code==409
        assert not calls
    finally:
        await client.aclose();await pool.aclose()


async def test_customer_auth_redirect_uses_configured_business_entry(monkeypatch):
    pool,client,calls,_=setup(monkeypatch,managed_sessions=True,control_public='https://control.test',entry_url='https://site.test/app')
    try:
        response=await client.get('/auth/login',headers={'accept':'text/html'})
        assert response.status_code==302
        assert response.headers['location']=='https://site.test/app'
        assert not calls
    finally:
        await client.aclose();await pool.aclose()


def test_customer_entry_config_rejects_unsafe_urls():
    import pytest
    from mirror.config import Settings
    required = dict(upstream_origin="https://upstream.test", proxy=None, cookies={}, user_agent="test", originator="test")
    for value in ("//evil.test", "javascript:alert(1)", "https://user:secret@site.test/app", "https://site.test/app?next=evil", "https://site.test/app#x", "https://site.test/\napp"):
        with pytest.raises(ValueError):
            Settings(**required, entry_url=value)
    assert Settings(**required, control_public="https://control.test").authorization_entry == "https://control.test/admin/access"
