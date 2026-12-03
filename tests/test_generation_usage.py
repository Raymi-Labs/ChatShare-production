"""Paid usage follows actual ASGI delivery, never merely a successful HTTP start."""
import asyncio
import json
import sqlite3

import pytest
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from gateway import chat_access, generation, user
from utils import configs, entitlement_store, store, trials, usage_details

EMAIL = 'paid-generation@example.test'


@pytest.fixture
def paid(db):
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='paid-generation-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    store.create_order('paid-generation-order', EMAIL, 'plus-shared-1m', '39')
    assert store.activate_order('paid-generation-order', 2_000_000_000)
    eid = entitlement_store.sync_user_entitlements(EMAIL)['entitlements'][0]['entitlement_id']
    return chat_access.ChatAccess(store.get_user_auth(EMAIL)['user_id'], eid, 'plus', 'synthetic-account', 1)


def event(message):
    return ('data: ' + json.dumps(message) + '\n\n').encode()


@pytest.mark.parametrize('mode,expected', [('complete','success'), ('disconnect','cancelled'),
    ('send_error','cancelled'), ('body_error','failed'), ('error_frame','failed'),
    ('incomplete','failed'), ('research_handoff','processing'), ('research_complete','success'),
    ('pre_response_error','failed'), ('pre_response_runtime','failed')])
def test_paid_generation_has_one_durable_outcome_after_transport_exit(paid, mode, expected):
    async def run():
        token = chat_access._current.set(paid)
        try:
            research = mode.startswith('research')
            payload = json.dumps({'model': 'deep-research' if research else 'chat'}).encode()
            scope = {'type':'http', 'method':'POST', 'path':'/backend-api/conversation',
                     'headers':[], 'asgi':{'version':'3.0'}}
            received, sent = False, asyncio.Event()
            async def receive():
                nonlocal received
                if not received:
                    received = True
                    return {'type':'http.request','body':payload,'more_body':False}
                await sent.wait()
                if mode == 'disconnect':
                    return {'type':'http.disconnect'}
                await asyncio.Future()
            async def body():
                message = {'author':{'role':'assistant'},'status':'finished_successfully',
                    'end_turn':True, 'content':{'content_type':'text','parts':['PRIVATE_ANSWER']}}
                if mode == 'research_handoff':
                    message.update(recipient='web.run', metadata={'invoked_resource':'research'})
                elif research:
                    message['metadata'] = {'is_complete':True}
                yield event({'message':message})
                if mode == 'body_error':
                    raise RuntimeError('synthetic upstream failure')
                if mode == 'disconnect':
                    await asyncio.Future()
                if mode == 'error_frame':
                    yield event({'type':'error','error':{'code':'synthetic'}})
                if mode != 'incomplete':
                    yield b'data: [DONE]\n\n'
            @generation.generation_lifetime
            async def handler(request):
                await generation.admit_generation(request, 'synthetic-account')
                if mode == 'pre_response_runtime':
                    raise RuntimeError('synthetic handler failure')
                if mode == 'pre_response_error':
                    raise HTTPException(503, 'synthetic pre-response failure')
                return StreamingResponse(generation.observe_generation_stream(request, body()))
            async def send(message):
                assert usage_details.query(email=EMAIL)['records'][0]['outcome'] == 'processing'
                if mode == 'send_error':
                    raise OSError('synthetic downstream failure')
                if message['type'] == 'http.response.body':
                    sent.set()
            if mode in ('pre_response_error', 'pre_response_runtime'):
                with pytest.raises(HTTPException if mode == 'pre_response_error' else RuntimeError):
                    await handler(Request(scope, receive))
            else:
                response = await handler(Request(scope, receive))
                if mode in ('send_error','body_error'):
                    with pytest.raises(BaseExceptionGroup):
                        await response(scope, receive, send)
                else:
                    await response(scope, receive, send)
            result = usage_details.query(email=EMAIL)
            assert result['summary']['total'] == 1
            row = result['records'][0]
            assert row['outcome'] == expected
            assert row['generation_kind'] == ('research' if research else 'chat')
            assert row['trial_charge'] == trials.trial_state(EMAIL, strict=True)['used'] == 0
            assert 'PRIVATE_ANSWER' not in json.dumps(result)
        finally:
            chat_access._current.reset(token)
    # This unit isolates transport-delivery accounting; quota admission and its
    # real HTTP/SQLite integration are exercised by TC014 paid research tests.
    from utils import feature_quota_service
    async def synthetic_admission(context, body):
        return None
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(feature_quota_service, 'admit_research', synthetic_admission)
        asyncio.run(run())


def test_user_auth_read_failure_is_503_and_does_not_redirect_to_signin(paid, monkeypatch):
    signed = user._issue_session(EMAIL)
    request = Request({'type':'http','path':'/usage','headers':[(b'cookie',
        (configs.user_session_cookie+'='+signed).encode())]})
    original = store._connect
    def failing_connection(*args, **kwargs):
        conn = original(*args, **kwargs)
        conn.set_authorizer(lambda action,*rest: sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_READ else sqlite3.SQLITE_OK)
        return conn
    monkeypatch.setattr(store, '_connect', failing_connection)
    for authorize in (user._current_email, user.page_auth):
        with pytest.raises(HTTPException) as error:
            authorize(request)
        assert error.value.status_code == 503


def test_missing_or_revoked_session_remains_unauthorized(paid):
    assert store.create_user_session('paid-generation-sid', EMAIL)
    signed = user._issue_session(EMAIL, sid='paid-generation-sid')
    assert store.revoke_user_session('paid-generation-sid', email=EMAIL)
    for raw in ('', signed):
        request = Request({'type':'http','path':'/usage','headers':[(b'cookie',
            (configs.user_session_cookie+'='+raw).encode())]})
        with pytest.raises(HTTPException) as error:
            user._current_email(request)
        assert error.value.status_code == 401
