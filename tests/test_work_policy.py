"""Focused policy checks complement the protected HTTP acceptance tests."""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from gateway import work_policy as policy


@pytest.fixture(autouse=True)
def isolated_catalog(monkeypatch):
    monkeypatch.setattr(policy, "_catalogs", policy.OrderedDict())
    monkeypatch.setattr(policy, "_conversations", policy.OrderedDict())
    monkeypatch.setattr(policy, "_conversation_reads", {})


@pytest.fixture
def catalog_client():
    state = SimpleNamespace(work=False, calls=[], closes=0, status=200, missing=False)

    class Client:
        def __init__(self, **kwargs):
            state.calls.append(("create", kwargs))

        async def get(self, url, **kwargs):
            state.calls.append(("get", url, kwargs))
            item = {"slug": "example"}
            if not state.missing:
                item["is_work_mode_model"] = state.work
            return SimpleNamespace(status_code=state.status, json=lambda: {"models": [item]})

        async def close(self):
            state.closes += 1

    state.Client = Client
    return state


async def check(state, **kwargs):
    args = dict(account="account-a", base_url="http://upstream.test",
                headers={"chatgpt-account-id": "workspace-a"}, cookies={}, fp={},
                client_type=state.Client)
    body = kwargs.pop("body", {"model": "example", "conversation_origin": "chat"})
    args.update(kwargs)
    return await policy.enforce_work_policy(body, **args)


@pytest.mark.parametrize("raw", [b"[]", b"null", b"not json"])
def test_invalid_generation_payload_is_not_forwarded(raw):
    with pytest.raises(HTTPException, match="protocol_unsupported"):
        policy.conversation_payload(raw)


def test_explicit_work_is_rejected_without_network():
    with pytest.raises(HTTPException, match="Work"):
        policy.conversation_payload(json.dumps({"conversation_origin": "tpp"}).encode())


@pytest.mark.parametrize("change", [
    {"account": "account-b"},
    {"headers": {"chatgpt-account-id": "workspace-b"}},
    {"base_url": "http://another-upstream.test"},
])
async def test_catalog_cannot_cross_account_workspace_or_upstream(catalog_client, change):
    await check(catalog_client)
    catalog_client.work = True
    with pytest.raises(HTTPException, match="Work"):
        await check(catalog_client, **change)
    assert catalog_client.closes == 2


async def test_catalog_expiry_rechecks_previously_allowed_model(catalog_client, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(policy.time, "monotonic", lambda: clock[0])
    await check(catalog_client)
    catalog_client.work = True
    await check(catalog_client)
    assert catalog_client.closes == 1
    clock[0] += policy.CATALOG_TTL_SECONDS
    with pytest.raises(HTTPException, match="Work"):
        await check(catalog_client)
    assert catalog_client.closes == 2


async def test_unknown_model_refresh_failure_does_not_poison_known_chat(catalog_client):
    await check(catalog_client)
    catalog_client.status = 503
    with pytest.raises(HTTPException, match="protocol_unsupported"):
        await check(catalog_client, body={"model": "unknown"})
    await check(catalog_client)
    assert catalog_client.closes == 2


async def test_missing_model_flag_is_not_assumed_chat(catalog_client):
    catalog_client.missing = True
    with pytest.raises(HTTPException, match="protocol_unsupported"):
        await check(catalog_client)
    assert catalog_client.closes == 1


async def test_cache_has_bounded_scope_count(catalog_client, monkeypatch):
    monkeypatch.setattr(policy, "MAX_CATALOG_SCOPES", 2)
    for account in ("a", "b", "c", "a"):
        await check(catalog_client, account=account)
    assert len(policy._catalogs) == 2
    assert catalog_client.closes == 4  # a was evicted, so it must be rechecked.


def test_conflicting_duplicate_catalog_entries_cannot_hide_work():
    assert policy._parse_catalog({"models": [
        {"slug": "same", "is_work_mode_model": True},
        {"slug": "same", "is_work_mode_model": False},
    ]}) == {"same": True}


@pytest.mark.parametrize("raw", [
    b'{"model":"work","model":"chat"}',
    b'{"conversation_origin":"tpp","conversation_origin":"chat"}',
])
def test_duplicate_fields_cannot_create_different_upstream_interpretation(raw):
    with pytest.raises(HTTPException, match="protocol_unsupported"):
        policy.conversation_payload(raw)


@pytest.mark.parametrize("identifier", ["../../models", "id?model=work", "", 12, {}, []])
async def test_invalid_continuation_identifier_never_reaches_network(catalog_client, identifier):
    with pytest.raises(HTTPException, match="protocol_unsupported"):
        await check(catalog_client, body={"model": "example", "conversation_id": identifier})
    assert catalog_client.calls == []


@pytest.mark.parametrize("detail", [
    {},
    {"conversation_id": "99999999-1111-2222-3333-444444444444", "conversation_origin": None},
    {"conversation_id": "11111111-2222-3333-4444-555555555555"},
    {"conversation_id": "11111111-2222-3333-4444-555555555555", "conversation_origin": "future"},
])
async def test_unknown_or_mismatched_history_cannot_generate(catalog_client, detail):
    class Client(catalog_client.Client):
        async def get(self, url, **kwargs):
            if "/conversation/" in url:
                assert kwargs["allow_redirects"] is False
                assert "no-cache" in kwargs["headers"]["Cache-Control"]
                return SimpleNamespace(status_code=200, json=lambda: detail)
            return await super().get(url, **kwargs)
    with pytest.raises(HTTPException, match="protocol_unsupported"):
        await check(catalog_client, client_type=Client,
                    body={"model": "example", "conversation_id": "11111111-2222-3333-4444-555555555555"})
    assert not [call for call in catalog_client.calls if call[0] == "get"]


@pytest.mark.parametrize("command", [
    {"type": "connect", "presence": {"type": "presence", "state": "foreground"}},
    {"type": "presence", "state": "background"},
    {"type": "subscribe", "topic_id": "topic"},
    {"type": "subscribe", "topic_id": "topic", "offset": "offset"},
    {"type": "subscribe", "topic_id": "topic", "offset": 1},
    {"type": "unsubscribe", "topic_id": "topic"},
])
def test_official_pubsub_shapes(command):
    from gateway.ws_relay import is_pubsub_frame
    assert is_pubsub_frame(json.dumps([{"id": 1, "command": command}]))
    assert is_pubsub_frame("[]")


@pytest.mark.parametrize("frame", [
    '{}', 'null', '[true]',
    '[{"id":true,"command":{"type":"presence","state":"foreground"}}]',
    '[{"id":"1","command":{"type":"presence","state":"foreground"}}]',
    '[{"id":1,"id":2,"command":{"type":"presence","state":"foreground"}}]',
    '[{"id":1,"command":{"type":"presence","state":"foreground","model":"work"}}]',
    '[{"id":1,"command":{"type":"connect","presence":{"type":"presence","state":"foreground","messages":[]}}}]',
    '[{"id":1,"command":{"type":"subscribe","topic_id":"x","offset":{"model":"work"}}}]',
    '[{"id":1,"command":{"type":"unsubscribe","topic_id":"x","offset":"x"}}]',
    '[{"id":1,"command":{"type":"subscribe","topic_id":""}}]',
    '[{"id":1,"command":{"type":"presence","state":"unknown"}}]',
    '[{"id":1,"command":{"type":"presence","state":"foreground"}},{"id":2,"command":{"type":"generate"}}]',
])
def test_entire_pubsub_batch_must_have_proven_shape(frame):
    from gateway.ws_relay import is_pubsub_frame
    assert not is_pubsub_frame(frame)


async def test_continuation_checks_coalesce_and_reuse_verified_chat(catalog_client, monkeypatch):
    import asyncio
    monkeypatch.setattr(policy, '_conversations', policy.OrderedDict())
    monkeypatch.setattr(policy, '_conversation_reads', {})
    cid = '11111111-2222-3333-4444-555555555555'
    calls = []
    class Client(catalog_client.Client):
        async def get(self, url, **kwargs):
            if '/conversation/' in url:
                calls.append(url)
                await asyncio.sleep(0)
                return SimpleNamespace(status_code=200, json=lambda: {
                    'conversation_id': cid, 'conversation_origin': None})
            return await super().get(url, **kwargs)
    await asyncio.gather(*(check(catalog_client, client_type=Client,
        body={'model': 'example', 'conversation_id': cid}) for _ in range(4)))
    await check(catalog_client, client_type=Client, body={'model': 'example', 'conversation_id': cid})
    assert len(calls) == 1
    await check(catalog_client, client_type=Client, account='another-account',
                body={'model': 'example', 'conversation_id': cid})
    assert len(calls) == 2


async def test_verified_new_chat_stream_can_continue_without_history_read(catalog_client, monkeypatch):
    monkeypatch.setattr(policy, '_conversations', policy.OrderedDict())
    cid = '11111111-2222-3333-4444-555555555555'
    proof = await check(catalog_client)
    proof(cid)
    await check(catalog_client, body={'model': 'example', 'conversation_id': cid})
    assert len([x for x in catalog_client.calls if x[0] == 'get']) == 1
    with pytest.raises(HTTPException, match='Work'):
        await check(catalog_client, body={'model': 'example', 'conversation_id': cid,
                                         'conversation_origin': 'tpp'})


async def test_conversation_proof_expires_and_does_not_override_upstream_work(catalog_client, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(policy.time, 'monotonic', lambda: clock[0])
    cid = '11111111-2222-3333-4444-555555555555'
    proof = await check(catalog_client)
    proof(cid)
    clock[0] += policy.CONVERSATION_TTL_SECONDS + 1
    class Client(catalog_client.Client):
        async def get(self, url, **kwargs):
            if '/conversation/' in url:
                return SimpleNamespace(status_code=200, json=lambda: {
                    'conversation_id': cid, 'conversation_origin': 'tpp'})
            return await super().get(url, **kwargs)
    with pytest.raises(HTTPException, match='Work'):
        await check(catalog_client, client_type=Client,
                    body={'model': 'example', 'conversation_id': cid})


@pytest.mark.parametrize('origin', ['tpp', 'future-mode', 'MISSING'])
async def test_history_proof_cannot_admit_unproven_work(origin):
    cid = '11111111-2222-3333-4444-555555555555'
    payload = {'conversation_id': cid}
    if origin != 'MISSING': payload['conversation_origin'] = origin
    policy.remember_history_chat(json.dumps(payload), cid, account='a', base_url='https://official.test', headers={})
    assert not policy._conversations


async def test_verified_chat_survives_credential_rotation(db, catalog_client):
    from utils import store
    store.upsert_account('old-key', real_email='account@example.invalid', plan_type='plus')
    remember = await check(catalog_client, account='old-key')
    cid = '11111111-1111-4111-8111-111111111111'
    remember(cid)
    assert store.rename_account('old-key', 'new-key')
    await check(catalog_client, account='new-key', body={'model': 'example', 'conversation_id': cid})
    assert len([c for c in catalog_client.calls if c[0] == 'get']) == 1
