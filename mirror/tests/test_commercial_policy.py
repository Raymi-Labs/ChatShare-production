import pytest
from mirror import policy
from mirror.accounts import Account

@pytest.mark.parametrize('pool',['shared_5','shared_3','exclusive'])
def test_account_takeover_and_private_work_apis_never_open(pool):
    """Stage A opens the Work *surface*; the private API families stay closed."""
    p=policy.for_account('plus',pool)
    for path in ['backend-api/settings/user','backend-api/accounts/delete','backend-api/accounts/email','backend-api/accounts/password','backend-api/codex/tasks','backend-api/work/tasks']:
        assert p.match(path,'POST') is None

def test_only_trusted_exclusive_metadata_opens_measured_webchat_surface():
    assert policy.for_account('plus','shared_5').match('backend-api/memories','GET') is None
    assert policy.for_account('plus','exclusive').match('backend-api/memories','GET')
    assert policy.for_account('plus','exclusive').match('backend-api/share/v2/create','POST')
    assert policy.for_account('plus','shared_3').match('backend-api/share/v2/create','POST') is None
    with pytest.raises(ValueError):policy.for_account('plus','unknown')

def test_account_metadata_default_remains_legacy():
    assert Account.from_json({'account_id':'synthetic'}).pool_policy=='legacy'
    assert Account.from_json({'account_id':'synthetic','pool_policy':'exclusive'}).pool_policy=='exclusive'


def test_public_share_requires_current_tenant_conversation():
    class Book:
        def owns(self,resource,seat):return resource=='owned' and seat=='s'
    assert policy.authorize_share('backend-api/share/v2/create','POST',b'{"conversation_id":"owned"}',Book(),'s')
    assert not policy.authorize_share('backend-api/share/v2/create','POST',b'{"conversation_id":"other"}',Book(),'s')
    assert not policy.authorize_share('backend-api/share/v2/create','POST',b'{}',Book(),'s')


def test_exclusive_profile_and_settings_are_reachable_without_opening_takeover():
    exclusive = policy.for_account('plus', 'exclusive')
    shared = policy.for_account('plus', 'shared_5')
    assert shared.shown
    assert not exclusive.shown
    assert not any(s.css == 'nav' or s.css.startswith('[role="menu"]') for s in exclusive.scopes)
    assert exclusive.account_wide
    for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        assert exclusive.match('backend-api/settings/user', method) is None
        assert exclusive.match('backend-api/accounts/password', method) is None


def test_exclusive_settings_navigation_preserves_security_boundary():
    p=policy.for_account('plus','exclusive')
    assert not any(s.css=='nav' for s in p.scopes)
    assert any('账户安全与登录' in c.labels for c in p.closed)
    assert p.match('settings/security','GET') is None


def test_exclusive_message_share_requires_owned_attachment():
    import json
    class Book:
        def owns(self, resource, seat): return resource == 'owned' and seat == 's'
    path='backend-api/share/post'
    p=policy.for_account('plus','exclusive')
    assert p.match(path,'POST')
    for pool in ('shared_3','shared_5','legacy'):
        assert policy.for_account('plus',pool).match(path,'POST') is None
    valid={'attachments_to_create':[{'conversation_id':'owned','kind':'message_slice','message_ids':['message-1']}]}
    assert policy.authorize_share(path,'POST',json.dumps(valid).encode(),Book(),'s')
    for body in ({}, {'attachments_to_create':[]}, {'attachments_to_create':[{'conversation_id':'other','kind':'message_slice','message_ids':['m']}]}, {'attachments_to_create':[{'conversation_id':'owned','kind':'message_slice','message_ids':[]}]}, {**valid,'account_id':'other'}):
        assert not policy.authorize_share(path,'POST',json.dumps(body).encode(),Book(),'s')
    assert not policy.authorize_share(path,'POST',json.dumps(valid).encode(),Book(),'other')
    assert not policy.authorize_share(path,'DELETE',json.dumps(valid).encode(),Book(),'s')


@pytest.mark.asyncio
async def test_work_account_level_routes_are_owned_by_the_owner_seat(proxy):
    """The wall allows Work's account-level reads; the seat table decides whose.

    The mounted-files capability is scoped by the `library` content id through
    `authorize_resources` (owner passes, another seat is refused). The other
    account-level collections have nothing to attribute per item, so the owner
    sees them and another seat gets an empty collection. Neither is a general
    widening: the same routes on a shared account do not hand a passenger the
    account's data.
    """
    from tests.conftest import as_seat
    client, base, _, upstream = proxy
    pages = {
        '/backend-api/files/library/mounted/capabilities':
            ('application/json', b'{"mounts":[{"id":"m1"}]}'),
        '/backend-api/automations':
            ('application/json', b'{"items":[{"id":"a1"}],"total":1}'),
        '/backend-api/tpp/default-tab-recommendation':
            ('application/json', b'{"items":[{"id":"t1"}],"total":1}'),
        '/backend-api/wham/onboarding/web/tiles':
            ('application/json', b'{"items":[{"id":"tile1"}],"total":1}'),
        '/backend-api/settings/announcement_viewed':
            ('application/json', b'{"items":[{"id":"ann1"}],"total":1}'),
        '/backend-api/amphora/clear_settings_cache':
            ('application/json', b'{"items":[{"id":"c1"}],"total":1}'),
    }
    upstream.pages.update(pages)
    gets = {'/backend-api/files/library/mounted/capabilities',
            '/backend-api/automations'}
    # The four low-risk reads carry no account collection, so `keep` lets every
    # seat through; the two account-content families are scoped.
    low_risk = {'/backend-api/tpp/default-tab-recommendation',
                '/backend-api/wham/onboarding/web/tiles',
                '/backend-api/settings/announcement_viewed',
                '/backend-api/amphora/clear_settings_cache'}
    for path in pages:
        method = 'GET' if path in gets else 'POST'
        owner = await client.request(method, base + path, headers=as_seat('owner'))
        assert owner.status_code == 200, (path, owner.status_code)
        other = await client.request(method, base + path, headers=as_seat('seat-1'))
        if path.startswith('/backend-api/files/library/'):
            # The item rule refuses a content id this seat does not own.
            assert other.status_code == 403, path
        elif path in low_risk:
            # No account collection in the body: allowed for every seat.
            assert other.status_code == 200, (path, other.status_code)
            assert other.json()['items'][0]['id'], path
        else:
            # `owner` mode empties the account-level collection.
            assert other.status_code == 200, (path, other.status_code)
            assert other.json()['items'] == [], path


@pytest.mark.asyncio
async def test_shared_message_share_rejects_foreign_before_upstream(proxy,monkeypatch):
    client,base,_,upstream=proxy
    chosen=policy.for_account('plus','shared_5')
    monkeypatch.setattr(policy,'for_account',lambda *args:chosen)
    path='/backend-api/share/post'
    from tests.conftest import as_seat
    response=await client.post(base+path,headers=as_seat('seat-1'),json={'attachments_to_create':[{'conversation_id':'foreign','kind':'message_slice','message_ids':['m']}]})
    assert response.status_code==403
    assert not any(r.target.startswith(path) for r in upstream.seen)


def test_exclusive_plugin_entry_does_not_inherit_shared_ui_denial():
    p=policy.for_account('plus','exclusive')
    assert not any('插件' in c.labels for c in p.closed)
    shared=policy.for_account('plus','shared_5')
    assert any('插件' in c.labels for c in shared.closed)
    assert any('Codex' in c.labels for c in p.closed)
    assert p.match('backend-api/accounts/password','PATCH') is None

@pytest.mark.parametrize('path', ['plugins','backend-api/ps/plugins/home','backend-api/ps/plugins/catalog-item'])
def test_exclusive_plugin_catalog_page_and_api(path):
    assert policy.for_account('plus','exclusive').match(path,'GET')
    if path == 'plugins':
        assert policy.for_account('plus','exclusive').match(path,'POST') is None
    for pool in ('shared_3','shared_5','legacy'):
        assert policy.for_account('plus',pool).match(path,'GET') is None

@pytest.mark.asyncio
async def test_public_share_keeps_official_permalink_and_scrubs_response(proxy,monkeypatch):
    import json
    from tests.conftest import as_seat
    client,base,_,upstream=proxy
    chosen=policy.for_account('plus','exclusive')
    monkeypatch.setattr(policy,'for_account',lambda *args:chosen)
    path='/backend-api/share/post'
    upstream.pages[path]=('application/json',json.dumps({'post':{'permalink':'https://chatgpt.com/s/t_test123','preview_image_url':'https://chatgpt.com/assets/example.png'},'accessToken':'must-not-leak'}).encode())
    response=await client.post(base+path,json={'attachments_to_create':[{'conversation_id':'c-new','kind':'message_slice','message_ids':['m']}]})
    assert response.status_code==200
    value=response.json()
    assert value['post']['permalink']=='https://chatgpt.com/s/t_test123'
    assert 'chatgpt.com/assets/' not in value['post']['preview_image_url']
    assert 'must-not-leak' not in response.text
