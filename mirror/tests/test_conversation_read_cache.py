import asyncio
import json
import time

import pytest

from mirror import app, seats
from tests.conftest import ACCOUNT
from tests.final_harness import Upstream, setup

PATH='/backend-api/conversation/owned'
BODY={'conversation_id':'owned','current_node':'answer','mapping':{'answer':{'message':{
    'author':{'role':'assistant'},'status':'finished_successfully','end_turn':True,
    'content':{'content_type':'text','parts':['real answer']}}}}}

@pytest.fixture
def context(monkeypatch):
    pool,client,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned','A')
    token,_=seats.issue_pass(seats.pass_key(''),ACCOUNT,'A',time.time()+300)
    return pool,client,calls,replies,{'cookie':seats.COOKIE+'='+token}

async def test_duplicate_owned_reads_coalesce_and_other_seat_cannot_read(context):
    pool,client,calls,replies,headers=context
    replies[PATH]=lambda:Upstream(json.dumps(BODY).encode())
    try:
        answers=await asyncio.gather(*(client.get(PATH,headers=headers) for _ in range(5)))
        assert all(a.status_code==200 for a in answers)
        assert sum(c[0].endswith(PATH) for c in calls)==1
        token,_=seats.issue_pass(seats.pass_key(''),ACCOUNT,'B',time.time()+300)
        response=await client.get(PATH,headers={'cookie':seats.COOKIE+'='+token})
        assert response.status_code==403
        assert 'real answer' not in response.text
    finally:await client.aclose();await pool.aclose()

async def test_cold_rate_limit_respects_retry_after_without_fake_success(context):
    pool,client,calls,replies,headers=context
    replies[PATH]=lambda:Upstream(b'{"private":"do not reflect"}',status=429,headers=[('retry-after','120')])
    try:
        for _ in range(3):
            answer=await client.get(PATH,headers=headers)
            assert answer.status_code==429
            assert 118<=int(answer.headers['retry-after'])<=120
            assert 'private' not in answer.text
        assert sum(c[0].endswith(PATH) for c in calls)==1
    finally:await client.aclose();await pool.aclose()

async def test_running_history_is_never_cached(context):
    pool,client,calls,replies,headers=context
    body=json.loads(json.dumps(BODY));body['mapping']['answer']['message']['end_turn']=False
    replies[PATH]=lambda:Upstream(json.dumps(body).encode())
    try:
        await client.get(PATH,headers=headers);await client.get(PATH,headers=headers)
        assert sum(c[0].endswith(PATH) for c in calls)==2
    finally:await client.aclose();await pool.aclose()

async def test_terminal_lastgood_bounded_and_mutation_invalidates(context):
    pool,client,calls,replies,headers=context
    replies[PATH]=lambda:Upstream(json.dumps(BODY).encode())
    try:
        assert (await client.get(PATH,headers=headers)).status_code==200
        key=next(k for k in app._cache if k[0]=='conversation' and f'pool={id(pool)}' in k[1])
        item=app._cache[key]
        app._cache[key]=(time.monotonic()-16,*item[1:])
        replies[PATH]=lambda:Upstream(b'{}',status=429,headers=[('retry-after','14')])
        answer=await client.get(PATH,headers=headers)
        assert answer.status_code==200 and answer.json()==BODY
        app._cache[key]=(time.monotonic()-61,*item[1:])
        answer=await client.get(PATH,headers=headers)
        assert answer.status_code==429
        assert answer.headers['x-chatshare-history-cooldown']=='1'
        assert int(answer.headers['retry-after'])<=14
        # Any authorized write invalidates the prior success, even if upstream
        # later refuses the write. Never show pre-write content as current.
        cooldown=next(k for k in app._cache if k[0]=='conversation-cooldown' and str(id(pool)) in k[1])
        del app._cache[cooldown]
        (await pool.worker(ACCOUNT)).gate._history_cooldown_until = 0
        replies[PATH]=lambda:Upstream(json.dumps(BODY).encode())
        assert (await client.get(PATH,headers=headers)).status_code==200
        await client.patch(PATH,json={'is_archived':True},headers=headers)
        replies[PATH]=lambda:Upstream(b'{}',status=429,headers=[('retry-after','14')])
        answer=await client.get(PATH,headers=headers)
        assert answer.status_code==429
    finally:await client.aclose();await pool.aclose()

async def test_plural_route_and_account_isolation(context):
    pool,client,calls,replies,headers=context
    path=PATH.replace('/conversation/','/conversations/')
    replies[path]=lambda:Upstream(json.dumps(BODY).encode())
    try:
        assert (await client.get(path,headers=headers)).status_code==200
        assert (await client.get(path,headers=headers)).status_code==200
        assert sum(c[0].endswith(path) for c in calls)==1
        pool.ledger(ACCOUNT).bind('A','b-2')
        assert (await client.get(path,headers=headers)).status_code==401
    finally:await client.aclose();await pool.aclose()

async def test_active_stream_does_not_serve_a_cached_terminal_tip(context):
    pool,client,calls,replies,headers=context
    replies[PATH]=lambda:Upstream(json.dumps(BODY).encode())
    try:
        assert (await client.get(PATH,headers=headers)).status_code==200
        pool._public_streams.add('synthetic-running-marker')
        replies[PATH]=lambda:Upstream(b'{}',status=429,headers=[('retry-after','14')])
        answer=await client.get(PATH,headers=headers)
        assert answer.status_code==429
        assert answer.headers['x-chatshare-history-cooldown']=='1'
    finally:
        pool._public_streams.clear()
        await client.aclose();await pool.aclose()

@pytest.mark.parametrize('patch', [
    {'author':{'role':'tool'}}, {'status':'in_progress'},
    {'content':{'content_type':'multimodal_text','parts':[]}},
    {'end_turn':False},
])
def test_only_explicit_ordinary_terminal_history_qualifies(patch):
    body=json.loads(json.dumps(BODY));body['mapping']['answer']['message'].update(patch)
    assert not app._finished_conversation(json.dumps(body).encode())

async def test_other_account_stream_does_not_disable_this_accounts_cache(context):
    pool,client,calls,replies,headers=context
    replies[PATH]=lambda:Upstream(json.dumps(BODY).encode())
    class OtherStream:
        _chatshare_account_id='other-account'
    try:
        pool._public_streams.add(OtherStream())
        assert (await client.get(PATH,headers=headers)).status_code==200
        assert (await client.get(PATH,headers=headers)).status_code==200
        assert sum(c[0].endswith(PATH) for c in calls)==1
    finally:
        pool._public_streams.clear()
        await client.aclose();await pool.aclose()

@pytest.mark.parametrize('literal',['init','id','experimental','implicit_message_feedback'])
def test_literal_conversation_routes_are_not_item_cache_entries(literal):
    from starlette.requests import Request
    path='backend-api/conversation/'+literal
    request=Request({'type':'http','method':'GET','scheme':'https','server':('test',443),
                     'path':'/'+path,'query_string':b'','headers':[]})
    assert app._cache_key(request,path,seats.Pass(ACCOUNT,'A')) is None
