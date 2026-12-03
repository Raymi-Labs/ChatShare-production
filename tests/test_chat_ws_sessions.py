"""Paid socket references stay device-bound and reusable for the live chat session."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from gateway import chat_access, history_continuity, ws_relay
from test_memory_fixture_support import prepared_memory_off
from utils import chat_sessions, configs, entitlement_store, seat_store, store

NOW = 1_800_000_000
HOST = 'plus.chatshare.test'
UPSTREAM = 'wss://ws.chatgpt.com/p0/ws/user/private-user?verify=private-verify'


@pytest.fixture
def session(db, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(store.time, 'time', lambda: clock[0])
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': HOST})
    monkeypatch.setattr(configs, 'chat_origins', {'plus': 'https://' + HOST})
    monkeypatch.setattr(ws_relay, 'pick_chatgpt_base_url', lambda: 'https://chatgpt.com')
    store.create_user_with_trial('socket@example.test', password_hash='synthetic', seed='socket-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    store.upsert_account('original-token', plan_type='plus', status='healthy')
    prepared_memory_off('original-token', now=NOW)
    store.create_order('paid-socket', 'socket@example.test', 'plus-shared-1m', '100')
    assert store.activate_order('paid-socket', NOW + 3600)
    eid = entitlement_store.sync_user_entitlements('socket@example.test', NOW)['entitlements'][0]['entitlement_id']
    assert entitlement_store.activate_entitlement('socket@example.test', eid, NOW)['status'] == 'active'
    secrets = []
    for sid in ('device-one', 'device-two'):
        store.create_user_session(sid, 'socket@example.test', now=NOW, expires_at=NOW + 7200)
        code = chat_sessions.issue_exchange(sid, eid, HOST, 'nonce-' + 'x' * 32, now=NOW)
        secrets.append(chat_sessions.consume_exchange(code, HOST, 'nonce-' + 'x' * 32, now=NOW))
    return SimpleNamespace(clock=clock, secret=secrets[0], other=secrets[1], eid=eid)


def test_reference_hash_binding_and_session_bounded_expiration(session):
    reference = chat_sessions.issue_socket_reference(session.secret, HOST, UPSTREAM)
    assert reference and session.secret not in reference and 'private' not in reference
    assert chat_sessions.resolve_socket_reference(reference, session.secret, HOST) == UPSTREAM
    assert chat_sessions.resolve_socket_reference(reference, session.other, HOST) is None
    assert chat_sessions.resolve_socket_reference(reference, session.secret, 'pro.chatshare.test') is None
    with store._connect() as conn:
        row = conn.execute('SELECT reference_digest,session_digest FROM chat_socket_refs').fetchone()
    assert row == (chat_sessions._digest(reference), chat_sessions._digest(session.secret))
    assert reference not in row and session.secret not in row
    with store._connect() as conn:
        session_expiry = conn.execute('SELECT expires_at FROM chat_sessions WHERE session_digest=?',
                                      (chat_sessions._digest(session.secret),)).fetchone()[0]
        reference_expiry = conn.execute('SELECT expires_at FROM chat_socket_refs').fetchone()[0]
    assert reference_expiry == session_expiry == NOW + 7200
    # Pin the reported boundary independently of any implementation TTL constant.
    session.clock[0] = NOW + 301
    assert chat_sessions.resolve_socket_reference(reference, session.secret, HOST) == UPSTREAM
    session.clock[0] = session_expiry
    assert chat_sessions.resolve_socket_reference(reference, session.secret, HOST) is None
    assert chat_sessions.authorize_session(session.secret, HOST) is None


def test_revoked_device_cannot_resolve_still_unexpired_reference(session):
    reference = chat_sessions.issue_socket_reference(session.secret, HOST, UPSTREAM)
    store.revoke_user_session('device-one', email='socket@example.test', now=NOW)
    assert chat_sessions.resolve_socket_reference(reference, session.secret, HOST) is None
    assert chat_sessions.issue_socket_reference(session.secret, HOST, UPSTREAM) is None
    assert chat_sessions.authorize_session(session.other, HOST) is not None


@pytest.mark.parametrize('url', [
    'wss://attacker.test/p0/ws/user/x?verify=private',
    'wss://ws.chatgpt.com.attacker.test/x',
    'wss://ws.chatgpt.com@attacker.test/x',
    'wss://user:password@ws.chatgpt.com/x',
    'ws://ws.chatgpt.com/x', 'wss://ws.chatgpt.com:8443/x',
    'wss://ws.chatgpt.com/x#fragment', 'wss://ws.chatgpt.com/\\attacker',
])
def test_paid_advertisement_rejects_untrusted_remote_capability(session, url):
    request = Request({'type': 'http', 'scheme': 'https', 'method': 'GET', 'path': '/',
                       'query_string': b'', 'headers': [(b'host', HOST.encode()),
                       (b'cookie', ('__Host-chatshare-session=' + session.secret).encode())]})
    context = chat_access.ChatAccess(**chat_sessions.authorize_session(session.secret, HOST))
    bound = chat_access._current.set(context)
    try:
        with pytest.raises(HTTPException) as exc:
            ws_relay.advertised_websocket_url(url, request)
        assert exc.value.status_code == 502
    finally:
        chat_access._current.reset(bound)
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM chat_socket_refs').fetchone()[0] == 0


@pytest.mark.parametrize('reconnect', [False, True], ids=['open-across-300s', 'reconnect-after-301s'])
def test_socket_survives_former_reference_ttl_and_rotation_uses_current_proxy(session, monkeypatch, reconnect):
    reference = chat_sessions.issue_socket_reference(session.secret, HOST, UPSTREAM)
    assert store.rename_account('original-token', 'rotated-token')
    selected, connected = [], []

    def fp(token):
        selected.append(token)
        return {'proxy_url': 'socks5://synthetic-proxy.test:1080', 'impersonate': 'safari15_3'}

    monkeypatch.setattr(ws_relay, 'get_fp', fp)
    command = '[{"id":1,"command":{"type":"presence","state":"foreground"}}]'

    class Remote:
        def __init__(self):
            self.messages = asyncio.Queue()
        async def send_str(self, text):
            assert text == command
            await self.messages.put(b'{"ack":true}')
        async def recv(self, timeout=None):
            return await self.messages.get(), 1

    class RemoteSession:
        def __init__(self, **kwargs):
            assert kwargs['proxy'] == 'socks5://synthetic-proxy.test:1080'
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        @asynccontextmanager
        async def ws_connect(self, url, **kwargs):
            connected.append(url)
            yield Remote()

    class Browser:
        cookies = {'__Host-chatshare-session': session.secret}
        headers = {'host': HOST}
        url = SimpleNamespace(query='')
        def __init__(self):
            self.queue = asyncio.Queue()
            self.received = []
        async def accept(self):
            # Exercise both an open socket crossing the old boundary and a new
            # handshake using the exact same browser URL after that boundary.
            if not reconnect:
                session.clock[0] = NOW + 301
            await self.queue.put({'type': 'websocket.receive', 'text': command})
        async def receive(self):
            return await self.queue.get()
        async def send_text(self, text):
            self.received.append(text)
            await self.queue.put({'type': 'websocket.disconnect', 'code': 1000})
        async def close(self, code=1000, **kwargs):
            assert code == 1000, 'The reusable URL must remain valid while its session is live'

    monkeypatch.setattr(ws_relay, 'AsyncSession', RemoteSession)
    browser = Browser()
    context = chat_access.ChatAccess(**chat_sessions.authorize_session(session.secret, HOST))
    bound = chat_access._current.set(context)
    try:
        asyncio.run(asyncio.wait_for(ws_relay.relay_user_socket(browser, 'ref/' + reference), 2))
        if reconnect:
            session.clock[0] = NOW + 301
            browser = Browser()
            asyncio.run(asyncio.wait_for(ws_relay.relay_user_socket(browser, 'ref/' + reference), 2))
    finally:
        chat_access._current.reset(bound)
    handshakes = 2 if reconnect else 1
    assert selected == ['rotated-token'] * handshakes and connected == [UPSTREAM] * handshakes
    assert browser.received == ['{"ack":true}']


def test_known_foreign_conversation_topic_is_not_forwardable(session):
    context = chat_access.ChatAccess(**chat_sessions.authorize_session(session.secret, HOST))
    cid = '11111111-1111-4111-8111-111111111111'
    store.upsert_conversation(cid, 'other-owner', context.account_id, 'Other', 'now', 'now')
    bound = chat_access._current.set(context)
    try:
        assert not ws_relay._known_topics_owned(
            '[{"id":1,"command":{"type":"subscribe","topic_id":"' + cid + '"}}]')
    finally:
        chat_access._current.reset(bound)


@pytest.mark.parametrize('invalidated', ['chat-expiry', 'device-expiry', 'device-revocation', 'entitlement-expiry', 'generation-rebind', 'account-rebind'])
def test_reusable_reference_rechecks_live_authorization_after_300_seconds(session, invalidated):
    reference = chat_sessions.issue_socket_reference(session.secret, HOST, UPSTREAM)
    session.clock[0] = NOW + 301
    with store._connect() as conn:
        expiry = conn.execute('SELECT expires_at FROM chat_socket_refs').fetchone()[0]
    assert expiry > session.clock[0], 'Exercise revocation, not the removed five-minute timeout'
    if invalidated == 'entitlement-expiry':
        session.clock[0] = NOW + 3600
    elif invalidated == 'device-revocation':
        store.revoke_user_session('device-one', email='socket@example.test', now=session.clock[0])
    else:
        if invalidated == 'account-rebind':
            store.upsert_account('replacement-token', plan_type='plus', status='healthy')
            prepared_memory_off('replacement-token', now=session.clock[0])
        with store._connect() as conn:
            if invalidated == 'chat-expiry':
                conn.execute('UPDATE chat_sessions SET expires_at=? WHERE session_digest=?',
                             (session.clock[0], chat_sessions._digest(session.secret)))
            elif invalidated == 'device-expiry':
                conn.execute('UPDATE user_sessions SET expires_at=? WHERE sid=?',
                             (session.clock[0], 'device-one'))
            else:
                seat = seat_store.get(conn, session.eid)
                target = (store.get_account('replacement-token')['account_id']
                          if invalidated == 'account-rebind' else seat.account_id)
                seat_store.bind(conn, seat.entitlement_id, target, seat.source_order_id, seat.density)
    assert chat_sessions.resolve_socket_reference(reference, session.secret, HOST) is None
    assert chat_sessions.issue_socket_reference(session.secret, HOST, UPSTREAM) is None


def test_history_continuation_reference_keeps_original_conversation_after_301_seconds(session):
    context = chat_access.ChatAccess(**chat_sessions.authorize_session(session.secret, HOST))
    cid = '22222222-2222-4222-8222-222222222222'
    store.upsert_conversation(cid, 'socket-seed', context.account_id, 'Trial history', 'now', 'now')
    source = history_continuity.select(context, cid)
    assert source.is_continuation
    reference = chat_sessions.issue_socket_reference(session.secret, HOST, UPSTREAM)
    history_continuity.bind_socket(reference, source)
    session.clock[0] = NOW + 301
    assert history_continuity.socket_parent(reference, session.secret, HOST) == cid
    assert history_continuity.socket_parent(reference, session.other, HOST) == ''
    assert history_continuity.socket_parent(reference, session.secret, 'pro.chatshare.test') == ''
    assert history_continuity.select(context, cid).account_id == source.account_id
    store.revoke_user_session('device-one', email='socket@example.test', now=session.clock[0])
    assert history_continuity.socket_parent(reference, session.secret, HOST) == ''
