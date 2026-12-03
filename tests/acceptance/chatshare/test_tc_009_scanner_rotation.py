"""TC004/009: history recovery follows its stable account through in-call ST rotation.

Run the real history reader with real SQLite rename_account. Only upstream
credential/browser context and HTTP transport boundaries are synthetic.
"""
import asyncio
from copy import deepcopy
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import test_tc_009_research_lifecycle as lifecycle
from gateway.frontend_sync import FrontendSessionError
from utils import experience_runner as runner, store

env = lifecycle.env
OLD = lifecycle.TOKEN
NEW = 'sess-synthetic-scanner-rotated'
FOREIGN = 'sess-synthetic-scanner-foreign'


@pytest.fixture
def reader(env, monkeypatch, make_access_token):
    task = lifecycle.recovering(env)
    access = {
        OLD: make_access_token(account_id='scanner-original', iat=lifecycle.NOW-100),
        NEW: make_access_token(account_id='scanner-original', iat=lifecycle.NOW),
        FOREIGN: make_access_token(account_id='scanner-foreign', iat=lifecycle.NOW),
    }
    fingerprints = {
        token: {'proxy_url': f'http://synthetic-{index}.invalid:8080',
                'impersonate': f'chrome{120+index}', 'user-agent': f'Synthetic UA {index}',
                'oai-device-id': f'synthetic-device-{index}',
                'screen': {'width': 1000}, 'proxy_name': 'synthetic-routing-metadata'}
        for index, token in enumerate((OLD, NEW, FOREIGN))}
    state = SimpleNamespace(task=task, access=access, fps=fingerprints, phase=None,
                            with_context=False, foreign=False, refresh_calls=[],
                            cookie_calls=[], gets=[], clients=[])

    def bundle(token):
        return json.dumps({'credential_set': {'session_token': token, 'access_token': access[token]}})

    store.upsert_account(OLD, refresh_info=bundle(OLD))
    store.upsert_account(FOREIGN, status='healthy', plan_type='plus', refresh_info=bundle(FOREIGN))

    def rotate():
        assert store.rename_account(OLD, NEW, refresh_info=bundle(NEW))
        assert store.get_account(NEW)['account_id'] == task.account_id

    async def verify(token):
        assert token == OLD
        if state.phase == 'verify':
            rotate()
            return access[NEW]
        return access[OLD]

    async def frontend(token, at, fp):
        state.refresh_calls.append((token, at, deepcopy(fp)))
        if state.phase == 'refresh':
            rotate()
        if not state.with_context:
            return None
        current = FOREIGN if state.foreign else (NEW if state.phase else OLD)
        row = store.get_account_snapshot(token=current)
        return {'req_token': current, 'stable_account_id': row['account_id'],
                'session': {'accessToken': access[current]},
                'cookies': {'__Secure-next-auth.session-token': current, 'cf_clearance': 'synthetic-context-jar'},
                'fingerprint': deepcopy(fingerprints[current]), 'revision': 'synthetic-revision'}

    def cookies(token, at):
        state.cookie_calls.append((token, at))
        return {'__Secure-next-auth.session-token': token, 'source': 'synthetic-cache'}

    class Response:
        status_code = 200

        async def atext(self):
            return json.dumps(env.history)

    class Client:
        def __init__(self, **kwargs):
            self.options, self.closed = kwargs, False
            state.clients.append(self)

        async def get(self, url, **kwargs):
            state.gets.append((url, deepcopy(kwargs), self.options))
            return Response()

        async def close(self):
            self.closed = True

    monkeypatch.setattr(runner, 'Client', Client)
    monkeypatch.setattr(runner, 'verify_token', verify)
    monkeypatch.setattr(runner, 'refresh_cached_frontend', frontend)
    monkeypatch.setattr(runner, 'get_fp', lambda token: deepcopy(fingerprints[token]))
    monkeypatch.setattr(runner, 'get_session_cookie', cookies)
    monkeypatch.setattr(runner, 'pick_chatgpt_base_url', lambda: 'https://scanner.test.invalid')
    return state


def read(state):
    return asyncio.run(runner._read_history(state.task, time.monotonic()+5))


@pytest.mark.parametrize('phase,with_context', [
    (None, False), (None, True), ('verify', False), ('verify', True), ('refresh', True)])
def test_reader_keeps_current_credentials_cookies_and_transport_on_original_account(reader, phase, with_context):
    reader.phase, reader.with_context = phase, with_context
    raw = read(reader)
    assert json.loads(raw)['conversation_id'] == lifecycle.PARENT
    expected = NEW if phase else OLD
    refreshed_from = NEW if phase == 'verify' else OLD
    assert reader.refresh_calls == [(refreshed_from, reader.access[refreshed_from], reader.fps[refreshed_from])]
    assert len(reader.gets) == 1
    url, request, transport = reader.gets[0]
    assert url == 'https://scanner.test.invalid/backend-api/conversations/'+lifecycle.PARENT
    assert request['params'] == {'include_has_versions': 'true', 'num_turns': 10}
    assert request['headers']['authorization'] == 'Bearer '+reader.access[expected]
    assert request['headers']['user-agent'] == reader.fps[expected]['user-agent']
    assert request['headers']['oai-device-id'] == reader.fps[expected]['oai-device-id']
    assert not {'proxy_url', 'proxy_name', 'screen', 'impersonate'} & request['headers'].keys()
    assert transport['proxy'] == reader.fps[expected]['proxy_url']
    assert transport['impersonate'] == reader.fps[expected]['impersonate']
    assert request['cookies']['__Secure-next-auth.session-token'] == expected
    if with_context:
        assert request['cookies']['cf_clearance'] == 'synthetic-context-jar'
        assert not reader.cookie_calls, 'Verified returned jar must not be replaced by a cache reread'
    else:
        assert reader.cookie_calls == [(expected, reader.access[expected])]
    assert reader.clients and all(client.closed for client in reader.clients)
    assert store.get_account(expected)['account_id'] == reader.task.account_id
    lifecycle.balance(2, 1)


def test_reader_never_uses_frontend_context_from_another_stable_account(reader):
    reader.with_context = reader.foreign = True
    try:
        read(reader)
    except (HTTPException, FrontendSessionError, ValueError, store.StoreError):
        pass
    assert not reader.gets, 'Foreign credentials must never fetch the original parent history'
    assert all(client.closed for client in reader.clients)
    lifecycle.balance(2, 1)
