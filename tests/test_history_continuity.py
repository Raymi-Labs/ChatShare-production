"""Paid authorization must not change the upstream owner of trial conversations."""
import json
import uuid
from dataclasses import replace

import httpx
import pytest

from gateway import chat_access
from utils import configs, store


@pytest.fixture
def continuity(db, monkeypatch):
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': 'plus.test', 'pro': 'pro.test'})
    monkeypatch.setattr(configs, 'chat_origins', {'plus': 'https://plus.test', 'pro': 'https://pro.test'})
    monkeypatch.setattr(configs, 'chat_website_origin', 'https://site.test')
    store.create_user_with_trial('a@example.test', password_hash='x', seed='seed-a', status='active',
                                trial_tier='plus', trial_total=3)
    uid = store.get_user_auth('a@example.test')['user_id']
    accounts = {}
    for name, tier in [('old', 'plus'), ('new', 'plus'), ('pro', 'pro')]:
        store.upsert_account(name, plan_type=tier, status='healthy')
        accounts[name] = store.get_account(name)['account_id']
    paid = chat_access.ChatAccess(uid, 'paid-a', 'plus', accounts['new'], 1)
    promo = chat_access.ChatAccess(uid, 'promotion-plus', 'plus', accounts['old'], 1)
    cid = str(uuid.uuid4())
    with store._connect() as c:
        c.execute('INSERT INTO promotion_pool VALUES(?,?,?)', (accounts['old'], 'benefits', 1))
        c.execute('INSERT INTO conversations(conv_id,seed,account,title,create_time,update_time) VALUES(?,?,?,?,?,?)',
                  (cid, promo.owner, accounts['old'], 'Trial notes', 'now', 'now'))
    return paid, promo, cid, accounts


def test_paid_history_includes_owned_trial_without_rewriting_owner(continuity):
    paid, promo, cid, _ = continuity
    token = chat_access._current.set(paid)
    try:
        assert cid in [x['id'] for x in chat_access.history()]
    finally:
        chat_access._current.reset(token)
    with store._connect() as c:
        assert c.execute('SELECT seed FROM conversations WHERE conv_id=?', (cid,)).fetchone()[0] == promo.owner


def test_source_selection_preserves_paid_authorization_and_legacy_owner(continuity):
    from gateway.history_continuity import select
    paid, promo, cid, accounts = continuity
    old = select(paid, cid)
    assert old.account_id == accounts['old']
    assert old.owner == promo.owner
    assert old.entitlement_id == paid.entitlement_id
    assert old.is_continuation
    assert select(paid, '') == paid
    assert select(replace(paid, user_id='other'), cid) == replace(paid, user_id='other')


def test_no_trial_or_free_or_cross_tier_upgrade(continuity):
    from gateway.history_continuity import select
    paid, promo, cid, accounts = continuity
    assert select(replace(paid, entitlement_id='free'), cid).account_id == accounts['new']
    assert select(replace(paid, entitlement_id='trial'), cid).account_id == accounts['new']
    pro = replace(paid, tier='pro', account_id=accounts['pro'])
    assert select(pro, cid).tier == 'plus'
    with store._connect() as c:
        c.execute('UPDATE accounts SET plan_type=? WHERE account_id=?', ('pro', accounts['old']))
    assert select(paid, cid) == paid


@pytest.mark.asyncio
async def test_http_routes_explicit_conversation_and_resets_for_new_chat(continuity, monkeypatch):
    paid, promo, cid, accounts = continuity
    monkeypatch.setattr(chat_access.chat_sessions, 'authorize_session', lambda *a: vars(paid))
    async def echo(scope, receive, send):
        body = b''
        if scope['method'] == 'POST':
            body = (await receive()).get('body', b'')
        current = chat_access.current()
        response = {'account': current.account_id, 'owner': current.owner, 'body': body.decode()}
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': json.dumps(response).encode()})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=chat_access.ChatAccessBoundary(echo)), base_url='https://plus.test') as client:
        headers = {'origin': 'https://plus.test', 'referer': 'https://plus.test/c/'+cid}
        r = await client.post('/backend-api/f/conversation', json={'conversation_id': cid}, headers=headers)
        assert r.json()['account'] == accounts['old']
        assert r.json()['owner'] == promo.owner
        assert json.loads(r.json()['body'])['conversation_id'] == cid
        r = await client.post('/backend-api/f/conversation', json={'conversation_id': None}, headers=headers)
        assert r.json()['account'] == accounts['new']
        r = await client.get('/backend-api/files/file-example/download', headers=headers)
        assert r.json()['account'] == accounts['old']
        r = await client.get('/', headers=headers)
        assert r.json()['account'] == accounts['new']
    assert chat_access.current() is None


@pytest.fixture
def paid_session(continuity, monkeypatch):
    import time
    from utils import entitlement_store, chat_sessions
    from test_memory_fixture_support import prepared_memory_off
    paid, promo, cid, accounts = continuity
    now = int(time.time())
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    prepared_memory_off('new', now=now)
    store.create_order('continuity-paid', 'a@example.test', 'plus-shared-1m', '31')
    assert store.activate_order('continuity-paid', now + 3600)
    eid = entitlement_store.sync_user_entitlements('a@example.test', now)['entitlements'][0]['entitlement_id']
    assert entitlement_store.activate_entitlement('a@example.test', eid, now)['status'] == 'active'
    store.create_user_session('continuity-device', 'a@example.test', now=now, expires_at=now+7200)
    nonce = 'nonce' + 'x' * 40
    code = chat_sessions.issue_exchange('continuity-device', eid, 'plus.test', nonce, now=now)
    secret = chat_sessions.consume_exchange(code, 'plus.test', nonce, now=now)
    return chat_access.ChatAccess(**chat_sessions.authorize_session(secret, 'plus.test')), secret, now


def test_paid_source_research_accounting_and_formal_pool_guard(continuity, paid_session):
    from gateway.history_continuity import select
    from utils import promotion_pool, promotions, usage_details, retention_cleanup
    paid, secret, now = paid_session
    _, promo, cid, accounts = continuity
    source = select(paid, cid)
    rid = usage_details.start(user_id=source.user_id, entitlement_id=source.entitlement_id,
        account_id=source.account_id, generation=source.generation, generation_kind='research')
    assert usage_details.finish(rid, outcome='success')
    with store._connect() as conn:
        assert paid.user_id in promotion_pool.active_user_ids(conn, accounts['old'], now)
        retention_cleanup.migrate(conn)
        retention_cleanup.register_conversation(conn, source, cid)
        assert not conn.execute('SELECT 1 FROM retention_resources WHERE resource_id=?', (cid,)).fetchone()
    with pytest.raises(promotions.PromotionError, match='福利权益|在途任务'):
        promotion_pool.set_purpose(accounts['old'], 'paid', now)


def test_opaque_socket_bound_to_paid_device_and_source(continuity, paid_session):
    from gateway.history_continuity import select, bind_socket, socket_parent
    from utils import chat_sessions
    paid, secret, now = paid_session
    _, _, cid, accounts = continuity
    source = select(paid, cid)
    ref = chat_sessions.issue_socket_reference(secret, 'plus.test', 'wss://ws.chatgpt.com/p0/ws/user/test')
    bind_socket(ref, source)
    assert socket_parent(ref, secret, 'plus.test') == cid
    assert socket_parent(ref, 'z'*40, 'plus.test') == ''
    assert socket_parent(ref, secret, 'pro.test') == ''
    store.revoke_user_session('continuity-device', email='a@example.test', now=now)
    assert socket_parent(ref, secret, 'plus.test') == ''


@pytest.mark.asyncio
async def test_expired_or_revoked_session_cannot_continue(continuity, paid_session):
    paid, secret, now = paid_session
    _, _, cid, _ = continuity
    async def echo(scope, receive, send):
        await send({'type':'http.response.start','status':200,'headers':[]})
        await send({'type':'http.response.body','body':b'ok'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=chat_access.ChatAccessBoundary(echo)), base_url='https://plus.test',
                                 headers={'cookie':'__Host-chatshare-session='+secret}) as client:
        assert (await client.get('/backend-api/conversation/'+cid)).status_code == 200
        store.revoke_user_session('continuity-device', email='a@example.test', now=now)
        assert (await client.get('/backend-api/conversation/'+cid)).status_code == 401


@pytest.mark.asyncio
async def test_concurrent_tabs_keep_separate_credentials(continuity, monkeypatch):
    import asyncio
    paid, promo, cid, accounts = continuity
    monkeypatch.setattr(chat_access.chat_sessions, 'authorize_session', lambda *a: vars(paid))
    async def echo(scope, receive, send):
        first = chat_access.current()
        await asyncio.sleep(0.01)
        assert chat_access.current() == first
        await send({'type':'http.response.start','status':200,'headers':[]})
        await send({'type':'http.response.body','body':first.account_id.encode()})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=chat_access.ChatAccessBoundary(echo)), base_url='https://plus.test') as client:
        rows = await asyncio.gather(*(client.get('/c/'+cid if i%2 else '/') for i in range(10)))
        assert [r.text for r in rows] == [accounts['old'] if i%2 else accounts['new'] for i in range(10)]


def test_downgrade_deleted_history_foreign_and_unavailable(continuity):
    from gateway.history_continuity import select
    from fastapi import HTTPException
    paid, promo, cid, accounts = continuity
    assert select(replace(paid, user_id='foreign'), cid).account_id == accounts['new']
    with store._connect() as c:
        c.execute('UPDATE accounts SET status=? WHERE account_id=?', ('disabled', accounts['old']))
    with pytest.raises(HTTPException) as error:
        select(paid, cid)
    assert error.value.status_code == 503
    with store._connect() as c:
        c.execute('UPDATE conversations SET is_visible=0 WHERE conv_id=?', (cid,))
    assert select(paid, cid) == paid


def test_original_trial_history_owner_is_preserved(continuity):
    from gateway.history_continuity import select
    paid, promo, cid, accounts = continuity
    with store._connect() as c:
        c.execute('UPDATE conversations SET seed=? WHERE conv_id=?', ('seed-a', cid))
    source = select(paid, cid)
    assert source.owner == 'seed-a'
    assert not source.is_trial
    assert source.source_entitlement_id == 'trial'


def test_original_research_binding_cannot_cross_user_account_or_conversation(continuity):
    from gateway.history_continuity import select
    from utils.usage_details import PaidResearch
    paid, promo, cid, accounts = continuity
    context = select(paid, cid)
    task = PaidResearch('req_old', paid.user_id, 'promotion-plus', accounts['old'],
                        1, cid, 'tool-message', 'upstream-task')
    assert task.matches(context)
    for changes in ({'user_id': 'foreign'}, {'account_id': accounts['new']},
                    {'source_conversation_id': str(uuid.uuid4())}):
        assert not task.matches(replace(context, **changes))
    assert not replace(task, entitlement_id='promotion-pro').matches(context)
