import pytest

from mirror import policy, seats


@pytest.mark.parametrize('path,method', [
 ('backend-api/memories','POST'),('backend-api/memories/example','DELETE'),
 ('backend-api/ps/plugins/example/install','POST'),
 ('backend-api/aip/connectors/example/connect','POST'),
 ('backend-api/projects','POST'),('backend-api/conversations','GET'),
 ('backend-api/files/library','GET'),('backend-api/user_system_messages','PATCH'),
 ('settings/personalization','GET'),('plugins','GET'),('g/g-example','GET')])
def test_exclusive_webchat_families(path,method):
    assert policy.for_account('plus','exclusive').match(path,method)

@pytest.mark.parametrize('path',[
 'api/auth/signout','api/auth/callback/credentials','backend-api/accounts/password',
 'backend-api/settings/user','backend-api/accounts/email','backend-api/security/passkeys',
 'backend-api/auth/session','backend-api/export','backend-api/conversations/export',
 'backend-api/accounts/mfa','backend-api/payments/checkout','backend-api/codex/tasks',
 'backend-api/work/tasks','backend-api/wham/tasks','codex','settings/security',
 'backend-api/unknown_admin_operation'])
def test_exclusive_restricted_families_fail_closed(path):
    methods = ('POST','PATCH','DELETE') if path == 'backend-api/settings/user' else ('GET','POST','PATCH','DELETE')
    for method in methods:
        assert policy.for_account('plus','exclusive').match(path,method) is None


def test_work_surface_is_reachable_but_codex_and_private_work_apis_stay_closed():
    """Stage A opens the Work **surface**, not its private API families.

    The page route and the same send path as chat are reachable; Codex stays
    closed, and `backend-api/work/**` (like `backend-api/codex/**`) is not in the
    whitelist, so it is refused by construction.
    """
    p = policy.for_account('plus', 'exclusive')
    assert p.match('work', 'GET')
    for path in ('codex', 'backend-api/codex/tasks',
                 'api/codex-cloud/tasks', 'backend-api/codex-app-server/tasks',
                 'backend-api/work/tasks'):
        for method in ('GET', 'POST', 'PATCH', 'DELETE'):
            assert p.match(path, method) is None, (path, method)
    # Work's account-level reads: the mounted-files capability and automations
    # are GETs; the four low-risk reads are POSTs.
    assert p.match('backend-api/files/library/mounted/capabilities', 'GET')
    assert p.match('backend-api/automations', 'GET')
    for path in ('backend-api/tpp/default-tab-recommendation',
                 'backend-api/wham/onboarding/web/tiles',
                 'backend-api/settings/announcement_viewed',
                 'backend-api/amphora/clear_settings_cache'):
        assert p.match(path, 'POST'), path


def test_exclusive_work_entry_is_open_and_codex_entry_stays_closed():
    """Stage A: 工作 is a reachable surface; Codex stays a closed entry."""
    p = policy.for_account('plus', 'exclusive')
    labels = {label for item in p.closed for label in item.labels}
    selectors = {selector for item in p.closed for selector in item.css}
    assert 'Codex' in labels
    assert 'Work' not in labels and '工作' not in labels, "工作 入口必须打开"
    assert 'a[href^="/codex"]' in selectors
    assert 'a[href^="/work"]' not in selectors, "工作 入口必须打开"


def test_exclusive_ui_only_keeps_security_and_work_boundaries():
    p=policy.for_account('pro','exclusive')
    assert p.account_wide and p.tools is None
    assert not p.shown and not p.removed
    assert not any(s.css in ('nav','[role="menu"]') for s in p.scopes)
    assert all('套餐' not in item.note for item in p.closed)
    assert any('Codex' in item.labels for item in p.closed)
    for pool in ('shared_3','shared_5','legacy'):
        shared=policy.for_account('plus',pool)
        assert not shared.account_wide and shared.tools is not None
        assert shared.match('backend-api/memories','POST') is None


def test_account_view_keeps_binding_and_storage_intent(tmp_path):
    book=seats.SeatBook(tmp_path/'book.json')
    book.bind('customer','b-1')
    scoped=book.scoped('customer','b-1',account_wide=True)
    assert scoped.owns('existing-conversation','customer')
    assert not scoped.owns('existing-conversation','different-customer')
    assert not scoped.owns('upload:signed-target','customer')
    assert scoped.claim('upload:signed-target','customer')
    assert scoped.owns('upload:signed-target','customer')
    book.bind('customer','b-2')
    assert not scoped.owns('existing-conversation','customer')
    assert not scoped.owns('upload:signed-target','customer')

@pytest.mark.asyncio
async def test_exclusive_real_proxy_keeps_account_content_but_never_credentials(proxy, monkeypatch):
    from tests.conftest import as_seat
    client,base,_,upstream=proxy
    chosen=policy.for_account('plus','exclusive')
    monkeypatch.setattr(policy,'for_account',lambda *args:chosen)
    r=await client.get(base+'/backend-api/conversations',headers=as_seat('customer'))
    assert r.status_code==200
    assert {row['id'] for row in r.json()['items']}=={'c1','c2','c3','c-new'}
    # Account-level collections are not emptied, even for new upstream schemas.
    upstream.pages['/backend-api/ps/plugins/installed']=('application/json',b'{"plugins":[{"id":"synthetic"}],"new_field":true}')
    r=await client.get(base+'/backend-api/ps/plugins/installed',headers=as_seat('customer'))
    assert r.status_code==200 and r.json()['plugins'][0]['id']=='synthetic'
    r=await client.get(base+'/api/auth/session',headers=as_seat('customer'))
    assert r.status_code==200
    assert 'test-token' not in r.text and 'sess-1' not in r.text
    assert 'session-token-from-our-bundle' not in r.text

@pytest.mark.asyncio
async def test_shared_cannot_request_exclusive_with_browser_input(proxy):
    from tests.conftest import as_seat
    client,base,_,upstream=proxy
    h={**as_seat('customer'),'x-pool-policy':'exclusive'}
    r=await client.get(base+'/backend-api/conversations?pool_policy=exclusive',headers=h)
    assert r.status_code==200 and r.json()['items']==[]
    r=await client.post(base+'/backend-api/memories?pool_policy=exclusive',headers=h,json={'text':'x'})
    assert r.status_code==403
    assert not any(r.target.startswith('/backend-api/memories') for r in upstream.seen)

@pytest.mark.asyncio
async def test_exclusive_expired_pass_stops_before_upstream(proxy,monkeypatch):
    import time

    from tests.conftest import pass_for
    client,base,_,upstream=proxy
    chosen=policy.for_account('plus','exclusive')
    monkeypatch.setattr(policy,'for_account',lambda *args:chosen)
    before=len(upstream.seen)
    r=await client.get(base+'/backend-api/conversations',headers={'Cookie':f'{seats.COOKIE}={pass_for("customer",ends_at=time.time()-10)}'})
    assert r.status_code in (401,403)
    assert len(upstream.seen)==before

@pytest.mark.parametrize('path',[
 'backend-api/wham/accounts/check','backend-api/accounts/check/v4-2023-04-27',
 'backend-api/accounts/optimized/check','backend-api/settings/user',
 'backend-api/settings/is_adult'])
def test_exclusive_keeps_readonly_official_bootstrap(path):
    p=policy.for_account('plus','exclusive')
    assert p.match(path,'GET')
    for method in ('POST','PATCH','DELETE'):
        assert p.match(path,method) is None
