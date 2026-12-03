import copy
import json
from pathlib import Path

import pytest
from starlette.datastructures import QueryParams
from mirror import research, seats

FIXTURE = json.loads((Path(__file__).parents[2] / 'tests/fixtures/research_widget_lifecycle.json').read_text())


def bound(tmp_path):
    book = seats.SeatBook(tmp_path / 'ledger.json')
    book.bind('A', 'b-1')
    book.bind('B', 'b-2')
    a, b = book.scoped('A', 'b-1'), book.scoped('B', 'b-2')
    a.claim(FIXTURE['parent_id'], 'A')
    return book, a, b


def learn(a):
    scanner = research.CreationScanner(a, 'A')
    for frame in FIXTURE['start_frames']:
        scanner.feed(('data: ' + json.dumps(frame) + '\n\n').encode())
    research.observe_history(a, 'A', FIXTURE['completed_history'])


def test_creation_chain_persists_and_filters_list(tmp_path):
    book, a, b = bound(tmp_path)
    learn(a)
    request = FIXTURE['control_request']
    assert research.authorize(a, 'A', research.CONTROL, 'POST', QueryParams(), json.dumps(request).encode())
    assert not research.authorize(b, 'B', research.CONTROL, 'POST', QueryParams(), json.dumps(request).encode())
    report = FIXTURE['completed_history']['messages'][0]['metadata']['chatgpt_sdk']['widget_state']
    report = json.loads(report)['report_message']['id']
    raw = json.dumps({'items': [{'conversation_id': FIXTURE['parent_id'], 'report_message_id': report},
                               {'conversation_id': 'B-parent', 'report_message_id': 'B-report'}]}).encode()
    assert len(json.loads(research.filter_reports(raw, a, 'A'))['items']) == 1
    restored = seats.SeatBook(tmp_path / 'ledger.json').scoped('A', 'b-1')
    assert research.authorize(restored, 'A', research.CONTROL, 'POST', QueryParams(), json.dumps(request).encode())


@pytest.mark.parametrize('change', ['tool', 'session', 'report', 'schema', 'name'])
def test_mixed_references_and_unknown_tools_denied(tmp_path, change):
    _, a, _ = bound(tmp_path)
    learn(a)
    body = copy.deepcopy(FIXTURE['control_request'])
    if change == 'tool': body['message_id'] = 'B-tool'
    elif change == 'session': body['params']['arguments']['session_id'] = 'B-session'
    elif change == 'name': body['params']['name'] = 'unknown'
    elif change == 'schema': body['params']['arguments']['extra'] = 'unknown'
    else: body['params'] = {'name': 'export', 'arguments': {'session_id': FIXTURE['session_id'], 'report_message_id': 'B-report', 'export_type': 'pdf'}}
    assert not research.authorize(a, 'A', research.CONTROL, 'POST', QueryParams(), json.dumps(body).encode())


def test_late_response_rebind_and_untrusted_history_cannot_grant(tmp_path):
    book, a, _ = bound(tmp_path)
    research.observe_history(a, 'A', FIXTURE['completed_history'])
    assert not a.research_relations('A')
    book.bind('A', 'b-3')
    learn(a)
    assert not book.scoped('A', 'b-3').research_relations('A')
    assert not a.research_relations('A')


@pytest.mark.parametrize('change', ['tool', 'session', 'report', 'schema', 'name'])
async def test_unauthorized_research_never_calls_gate(monkeypatch, change):
    from tests.final_harness import setup
    from tests.conftest import as_seat, ACCOUNT
    pool, client, calls, replies = setup(monkeypatch)
    a = pool.ledger(ACCOUNT).scoped('A', '')
    a.claim(FIXTURE['parent_id'], 'A')
    learn(a)
    body = copy.deepcopy(FIXTURE['control_request'])
    if change == 'tool': body['message_id'] = 'B-tool'
    elif change == 'session': body['params']['arguments']['session_id'] = 'B-session'
    elif change == 'name': body['params']['name'] = 'new_tool'
    elif change == 'schema': body['params']['arguments']['extra'] = 'unknown'
    else: body['params'] = {'name': 'export', 'arguments': {'session_id': FIXTURE['session_id'], 'report_message_id': 'B-report', 'export_type': 'pdf'}}
    try:
        response = await client.post('/' + research.CONTROL, json=body, headers=as_seat('A'))
        assert response.status_code == 403 and not calls
    finally:
        await client.aclose()
        await pool.aclose()


async def test_send_creation_then_poll_and_report_list_isolation(monkeypatch):
    from tests.final_harness import setup, Upstream
    from tests.conftest import as_seat, ACCOUNT
    from mirror.app import SEND_PATH
    pool, client, calls, replies = setup(monkeypatch)
    frames = b''.join(('data: ' + json.dumps(f) + '\n\n').encode() for f in FIXTURE['start_frames']) + b'data: [DONE]\n\n'
    replies['/' + SEND_PATH] = Upstream(frames, 'text/event-stream')
    replies['/backend-api/conversations/' + FIXTURE['parent_id']] = Upstream(json.dumps(FIXTURE['completed_history']).encode())
    try:
        r = await client.post('/' + SEND_PATH, json={}, headers=as_seat('A'))
        assert r.status_code == 200
        r = await client.get('/backend-api/conversations/' + FIXTURE['parent_id'], headers=as_seat('A'))
        assert r.status_code == 200
        r = await client.post('/' + research.CONTROL, json=FIXTURE['control_request'], headers=as_seat('A'))
        assert r.status_code == 200
        n = len(calls)
        r = await client.post('/' + research.CONTROL, json=FIXTURE['control_request'], headers=as_seat('B'))
        assert r.status_code == 403 and len(calls) == n
        relation = pool.ledger(ACCOUNT).scoped('A', '').research_relations('A')[0]
        replies['/' + research.REPORTS] = Upstream(json.dumps({'items': [
            {'conversation_id': relation['conversation'], 'report_message_id': relation['reports'][0]},
            {'conversation_id': 'B-parent', 'report_message_id': 'B-report', 'title': 'B private'}]}).encode())
        r = await client.get('/' + research.REPORTS, headers=as_seat('A'))
        assert r.status_code == 200 and b'B private' not in r.content and len(r.json()['items']) == 1
    finally:
        await client.aclose()
        await pool.aclose()


async def test_report_list_without_trusted_creation_does_not_leave_process(monkeypatch):
    from tests.final_harness import setup
    from tests.conftest import as_seat
    pool, client, calls, _ = setup(monkeypatch)
    try:
        for seat in ('A', 'B'):
            response = await client.get('/' + research.REPORTS, headers=as_seat(seat))
            assert response.status_code == 403 and not calls
    finally:
        await client.aclose(); await pool.aclose()
