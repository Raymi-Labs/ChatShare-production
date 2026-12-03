"""Real response boundary: stale workspace hints must not log out a valid seat."""
import json
import time
from http.cookies import SimpleCookie

import pytest

from mirror import seats
from tests.conftest import ACCOUNT
from tests.final_harness import Upstream, setup


def document(context, status='logged_in'):
    payload = json.dumps({'authStatus': status, 'sessionCookieContext': context})
    return ('<!doctype html><html><head><script type="application/json" '
            f'id="client-bootstrap">{payload}</script></head><body>Chat</body></html>').encode()


def cookies(response):
    result = SimpleCookie()
    for value in response.headers.get_list('set-cookie'):
        result.load(value)
    return result


@pytest.mark.parametrize('context', [
    {'account': 'workspace-current', 'epoch': 'epoch-current'},
    {'account': None, 'epoch': None},
])
async def test_document_reconciles_stale_hints_without_changing_seat(monkeypatch, context):
    pool, client, calls, replies = setup(monkeypatch, managed_sessions=True)
    replies['/'] = Upstream(document(context), 'text/html', headers=[
        ('set-cookie', '_account=older-upstream; Path=/'),
        ('set-cookie', 'unrelated=keep; Path=/')])
    token, _ = seats.issue_pass(seats.pass_key(''), ACCOUNT, 'A', time.time()+300)
    try:
        response = await client.get('/', headers={'cookie':
            f'{seats.COOKIE}={token}; _account=old-workspace; oai-client-session-epoch=old-epoch'})
        assert response.status_code == 200
        got = cookies(response)
        assert got['_account'].value == (context['account'] or 'personal')
        assert got['_account']['secure'] and not got['_account']['httponly']
        if context['epoch'] is None:
            assert got['oai-client-session-epoch']['max-age'] == '0'
        else:
            assert got['oai-client-session-epoch'].value == context['epoch']
        assert got['unrelated'].value == 'keep'
        assert seats.COOKIE not in got
        # The browser's workspace hint is never the upstream account authority.
        assert calls
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('body', [
    document({'account': 'x', 'epoch': 'e'}, 'logged_out'),
    document(None),
    document({'account': ['bad'], 'epoch': 'e'}),
    b'<html><script id="client-bootstrap">not-json</script></html>',
    b'<html>no bootstrap</html>',
])
async def test_absent_or_invalid_context_does_not_invent_login(monkeypatch, body):
    pool, client, _, replies = setup(monkeypatch, managed_sessions=True)
    replies['/'] = Upstream(body, 'text/html')
    token, _ = seats.issue_pass(seats.pass_key(''), ACCOUNT, 'A', time.time()+300)
    try:
        response = await client.get('/', headers={'cookie': seats.COOKIE+'='+token})
        assert response.status_code == 200
        assert '_account' not in cookies(response)
        assert 'oai-client-session-epoch' not in cookies(response)
    finally:
        await client.aclose()
        await pool.aclose()
