"""TC007: local browser identity stays coherent across upstream ST rotation.

The cache tests use real credential storage/leases and official HTML parsing;
only HTTP transport and account resolution/verification are synthetic.
"""
import asyncio
import json

import pytest
from starlette.requests import Request
from gateway import backend, chatgpt, chat_access, identity
from gateway import frontend_sync as frontend
from utils import store
from test_tc_004_frontend_cache import cached_account, env, saved


def request(path='/', query=''):
    return Request({'type':'http','method':'GET','path':path,'query_string':query.encode(),
                    'headers':[(b'host',b'pro.chatshare.test')], 'scheme':'https',
                    'server':('pro.chatshare.test',443),'client':('127.0.0.1',123)})


def setup_handlers(state, monkeypatch):
    row, meta = saved(state.account_id)
    token, access = row['token'], meta['credential_set']['access_token']
    async def resolve(_): return token
    async def verify(_): return access
    for module in (backend, chatgpt):
        monkeypatch.setattr(module, 'get_real_req_token', resolve)
        monkeypatch.setattr(module, 'verify_token', verify)
        monkeypatch.setattr(module, 'get_fp', lambda _: dict(state.fingerprint))
    monkeypatch.setattr(backend, 'resolve_seed_token', lambda _: 'synthetic-browser-owner')
    return token, access


def test_tc_007_explicit_browser_refresh_survives_its_own_st_rotation(cached_account, monkeypatch):
    state=cached_account
    old_token, old_access=setup_handlers(state,monkeypatch)
    result=asyncio.run(backend.auth_session(request('/api/auth/session','refresh=true')))
    assert len(state.auth_calls)==2, 'The refresh must actually reach official authentication'
    assert result.status_code==200, 'A successful own ST rotation must not become a browser 503'
    payload=json.loads(result.body)
    assert payload['user']['id'] and payload['account']['id']
    assert not payload.get('accessToken') and not payload.get('sessionToken')
    assert frontend.get_cached_frontend(old_token,old_access) is None


def test_tc_007_page_sets_integrity_cookie_from_its_rotated_context(cached_account, monkeypatch):
    state=cached_account
    setup_handlers(state,monkeypatch)
    # The verified official jar has this noncredential integrity cookie.
    real_fetch=frontend._fetch_official_html_sync
    def fetch(*args,**kwargs):
        result=real_fetch(*args,**kwargs)
        result['cookies']['__Secure-oai-is']='synthetic-integrity-new'
        return result
    monkeypatch.setattr(frontend,'_fetch_official_html_sync',fetch)
    state.clock[0]+=61
    result=asyncio.run(chatgpt._render_account_page(request(),'synthetic-browser-owner'))
    assert result.status_code==200
    assert '__Secure-oai-is=synthetic-integrity-new' in '; '.join(result.headers.getlist('set-cookie')), (
        'Own ST rotation must not discard the official page integrity cookie')


@pytest.mark.parametrize('tier',['plus','pro'])
def test_tc_007_account_list_matches_local_bootstrap_and_retains_capabilities(tier):
    context=chat_access.ChatAccess('site-user','entitlement-'+tier,tier,'stable-account',1)
    handle=chat_access._current.set(context)
    try:
        session=identity.local_chat_session({})
        aid=session['account']['id']; uid=session['user']['id']
        payload={'accounts':{'private-upstream-workspace':{'account':{
            'account_id':'private-upstream-workspace','account_user_id':'private-user__private-upstream-workspace',
            'plan_type':tier,'is_deactivated':False},'features':['search','images']}},
            'account_ordering':['private-upstream-workspace']}
        result=backend.sanitize_account_check(payload)
        assert aid in result['accounts'], 'Bootstrap account must exist in accounts/check'
        item=result['accounts'][aid]
        assert item['account']['account_id']==aid
        assert item['account']['account_user_id']==uid+'__'+aid
        assert item['account']['plan_type']==tier and item['features']==['search','images']
        assert result['account_ordering']==[aid]
        assert 'private-upstream-workspace' not in json.dumps(result)
    finally:
        chat_access._current.reset(handle)


def test_tc_007_hot_browser_session_is_returned_without_rotating(cached_account, monkeypatch):
    state=cached_account
    setup_handlers(state,monkeypatch)
    result=asyncio.run(backend.auth_session(request('/api/auth/session')))
    assert result.status_code==200
    assert len(state.auth_calls)==1
