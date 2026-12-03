"""Recovery must preserve creation provenance, not infer it from readable history."""
import copy
import json

import pytest

from mirror import research, seats
from tests.test_final_research import FIXTURE, bound, learn
from tests.test_research_launcher_schema import permitted


def poll():
    body = copy.deepcopy(FIXTURE['control_request'])
    body['launcher_host'] = 'chatgpt'
    return body


@pytest.mark.parametrize('envelope', ['v', 'root_add'])
def test_observed_full_message_envelope_records_trusted_creation(tmp_path, envelope):
    _, a, _ = bound(tmp_path)
    scanner = research.CreationScanner(a, 'A')
    frame = {'v': copy.deepcopy(FIXTURE['start_frames'][0]), 'c': 14}
    if envelope == 'root_add':
        frame.update(p='', o='add')
    wire = ('event: delta\r\ndata: ' + json.dumps(frame) + '\r\n\r\n').encode()
    for at in range(0, len(wire), 7):
        scanner.feed(wire[at:at + 7])
    assert permitted(a, poll())
    restored = seats.SeatBook(tmp_path / 'ledger.json').scoped('A', 'b-1')
    assert permitted(restored, poll())


@pytest.mark.parametrize('kind', ['patch', 'nested', 'foreign_parent', 'foreign_binding', 'session_mismatch'])
def test_wrapped_creation_does_not_authorize_unproven_references(tmp_path, kind):
    book, a, _ = bound(tmp_path)
    payload = copy.deepcopy(FIXTURE['start_frames'][0])
    frame = {'v': payload, 'c': 14}
    if kind == 'patch': frame.update(p='/message/content', o='replace')
    elif kind == 'nested': frame = {'v': {'v': payload}}
    elif kind == 'foreign_parent': payload['conversation_id'] = 'foreign-parent'
    elif kind == 'foreign_binding': book.bind('A', 'b-3')
    else: payload['message']['content']['text'] = '{"session_id":"foreign-session"}'
    research.CreationScanner(a, 'A').feed(('data: ' + json.dumps(frame) + '\n\n').encode())
    assert not a.research_relations('A')


def test_trusted_creation_survives_restart_before_report_arrives(tmp_path):
    _, a, _ = bound(tmp_path)
    scanner = research.CreationScanner(a, 'A')
    for frame in FIXTURE['start_frames']:
        wire = ('data: ' + json.dumps(frame) + '\n\n').encode()
        for at in range(0, len(wire), 11):
            scanner.feed(wire[at:at + 11])
    restored = seats.SeatBook(tmp_path / 'ledger.json').scoped('A', 'b-1')
    assert permitted(restored, poll())
    assert restored.research_relations('A')[0]['reports'] == []
    research.observe_history(restored, 'A', FIXTURE['completed_history'])
    assert len(restored.research_relations('A')[0]['reports']) == 1


def test_authoritative_ownership_hydrate_preserves_existing_creation(tmp_path):
    _, a, _ = bound(tmp_path)
    learn(a)
    restored = seats.SeatBook(tmp_path / 'ledger.json')
    restored.merge({FIXTURE['parent_id']: 'A@b-1'}, {}, {'A': 'b-1', 'B': 'b-2'})
    assert permitted(restored.scoped('A', 'b-1'), poll())


@pytest.mark.parametrize('legacy', [False, True])
def test_ownership_and_completed_history_cannot_recreate_lost_provenance(tmp_path, legacy):
    path = tmp_path / 'replacement.json'
    if legacy:
        path.write_text(json.dumps({'owned': {FIXTURE['parent_id']: 'A@b-1'},
                                    'bindings': {'A': 'b-1'}}))
    restored = seats.SeatBook(path)
    restored.merge({FIXTURE['parent_id']: 'A@b-1'}, {}, {'A': 'b-1'})
    a = restored.scoped('A', 'b-1')
    assert a.owns(FIXTURE['parent_id'], 'A')
    research.observe_history(a, 'A', FIXTURE['completed_history'])
    assert not a.research_relations('A')
    assert not permitted(a, poll())


def test_durable_relation_cannot_follow_rebinding(tmp_path):
    book, a, _ = bound(tmp_path)
    learn(a)
    book.bind('A', 'b-3')
    restored = seats.SeatBook(tmp_path / 'ledger.json')
    assert len(restored._research) == 1
    for binding in ('b-1', 'b-3'):
        scoped = restored.scoped('A', binding)
        research.observe_history(scoped, 'A', FIXTURE['completed_history'])
        assert not permitted(scoped, poll())


async def test_readable_completed_history_without_creation_still_denies_poll(monkeypatch):
    from tests.conftest import ACCOUNT, as_seat
    from tests.final_harness import Upstream, setup
    pool, client, calls, replies = setup(monkeypatch)
    a = pool.ledger(ACCOUNT).scoped('A', '')
    a.claim(FIXTURE['parent_id'], 'A')
    path = '/backend-api/conversations/' + FIXTURE['parent_id']
    replies[path] = Upstream(json.dumps(FIXTURE['completed_history']).encode())
    try:
        response = await client.get(path, headers=as_seat('A'))
        assert response.status_code == 200
        assert not a.research_relations('A')
        calls.clear()
        response = await client.post('/' + research.CONTROL, json=poll(), headers=as_seat('A'))
        assert response.status_code == 403
        assert response.headers['x-chatshare-denied'] == '1'
        assert not calls
    finally:
        await client.aclose()
        await pool.aclose()


async def test_wrapped_creation_through_real_send_route_permits_poll(monkeypatch):
    from mirror.app import SEND_PATH

    from tests.conftest import ACCOUNT, as_seat
    from tests.final_harness import Upstream, setup
    pool, client, _, replies = setup(monkeypatch)
    frames = b''.join(('data: ' + json.dumps({'v': f, 'c': i}) + '\n\n').encode()
                      for i, f in enumerate(FIXTURE['start_frames']))
    replies['/' + SEND_PATH] = Upstream(frames + b'data: [DONE]\n\n', 'text/event-stream')
    try:
        response = await client.post('/' + SEND_PATH, json={}, headers=as_seat('A'))
        assert response.status_code == 200
        a = pool.ledger(ACCOUNT).scoped('A', '')
        assert a.owns(FIXTURE['parent_id'], 'A')
        assert len(a.research_relations('A')) == 1
        response = await client.post('/' + research.CONTROL, json=poll(), headers=as_seat('A'))
        assert response.status_code == 200
        response = await client.post('/' + research.CONTROL, json=poll(), headers=as_seat('B'))
        assert response.status_code == 403
    finally:
        await client.aclose()
        await pool.aclose()
