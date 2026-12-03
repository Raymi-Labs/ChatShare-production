import json

import pytest
from starlette.datastructures import QueryParams

from mirror import policy


@pytest.mark.parametrize('pool', ['shared_5','shared_3','legacy'])
def test_shared_cannot_write_exclusive_preferences(pool):
    p=policy.for_account('plus',pool)
    for path in ('settings/account_user_setting','user_system_messages','personality_settings_impression'):
        assert p.match('backend-api/'+path,'PATCH') is None


def test_exclusive_memory_setting_is_narrow():
    p=policy.for_account('plus','exclusive')
    path='backend-api/settings/account_user_setting'
    assert p.match(path,'PATCH')
    assert policy.authorize_preferences(path,'PATCH',QueryParams('feature=m3m&value=true'),b'')
    for q in ('feature=email&value=true','feature=m3m&value=true&email=x','feature=m3m&feature=email&value=true','feature=m3m&value=1'):
        assert not policy.authorize_preferences(path,'PATCH',QueryParams(q),b'')
    assert not policy.authorize_preferences(path,'POST',QueryParams('feature=m3m&value=true'),b'')
    assert not policy.authorize_preferences(path,'PATCH',QueryParams('feature=m3m&value=true'),b'{"email":"x"}')


def test_exclusive_instructions_reject_unknown_account_fields():
    path='backend-api/user_system_messages';q=QueryParams()
    assert policy.authorize_preferences(path,'PATCH',q,b'{"traits_model_message":"Synthetic instruction"}')
    for data in ({'email':'x'},{'password':'x'},{'traits_model_message':{'email':'x'}},{'traits_model_message':'x'*16001}):
        assert not policy.authorize_preferences(path,'PATCH',q,json.dumps(data).encode())
    assert not policy.authorize_preferences(path,'PATCH',q,b'{"traits_model_message":"a","traits_model_message":"b"}')


@pytest.mark.asyncio
async def test_preference_validation_runs_before_upstream(proxy,monkeypatch):
    client,base,_,upstream=proxy
    chosen=policy.for_account('plus','exclusive')
    monkeypatch.setattr(policy,'for_account',lambda *args,**kwargs:chosen)
    path='/backend-api/settings/account_user_setting'
    upstream.pages[path]=('application/json',b'{}')
    response=await client.patch(base+path+'?feature=email&value=true')
    assert response.status_code==403
    assert not any(r.target.startswith(path) for r in upstream.seen)
    response=await client.patch(base+path+'?feature=m3m&value=true')
    assert response.status_code==200
    assert len([r for r in upstream.seen if r.target.startswith(path)])==1
