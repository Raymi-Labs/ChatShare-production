"""Trusted creation is read before mandatory browser screening, never instead of it."""
import copy
import json

import pytest
from mirror.app import SEND_PATH

from mirror import research, screen
from tests.conftest import ACCOUNT, as_seat
from tests.final_harness import Upstream, setup
from tests.test_final_research import FIXTURE


def test_default_screen_does_not_strip_research_session_field_names():
    # Empty metadata in observed history is not by itself evidence of scrubbing.
    from mirror.boundary import screen_event
    frame = FIXTURE['start_frames'][0]
    safe = screen_event(('data: ' + json.dumps(frame) + '\n\n').encode(),
                        screen.Screener('', ACCOUNT))
    payload = json.loads(safe.decode().strip().removeprefix('data: '))
    assert research.invocation(payload['message']) is not None


@pytest.mark.parametrize('wrapped', [False, True])
async def test_raw_creation_precedes_screening_but_client_bytes_remain_screened(monkeypatch, wrapped):
    pool, client, _, replies = setup(monkeypatch)
    worker = await pool.worker(ACCOUNT)
    # Exercise the real screener's known-secret replacement, not a permissive mock.
    session = FIXTURE['session_id']
    worker.screener = screen.Screener('', ACCOUNT, lambda: [session])
    frame = copy.deepcopy(FIXTURE['start_frames'][0])
    frame['message']['metadata']['sessionToken'] = 'synthetic-protected-credential'
    if wrapped:
        frame = {'v': frame, 'c': 1}
    wire = ('data: ' + json.dumps(frame) + '\n\ndata: [DONE]\n\n').encode()
    upstream = Upstream(wire, 'text/event-stream')
    replies['/' + SEND_PATH] = upstream
    try:
        response = await client.post('/' + SEND_PATH, json={}, headers=as_seat('A'))
        assert response.status_code == 200
        assert session.encode() not in response.content
        assert b'synthetic-protected-credential' not in response.content
        a = pool.ledger(ACCOUNT).scoped('A', '')
        assert a.owns(FIXTURE['parent_id'], 'A')  # Claim ran before research.
        rows = a.research_relations('A')
        assert len(rows) == 1
        assert rows[0]['session'] == session  # Internal raw evidence was preserved.
        request = copy.deepcopy(FIXTURE['control_request'])
        request['launcher_host'] = 'chatgpt'
        response = await client.post('/' + research.CONTROL, json=request, headers=as_seat('A'))
        assert response.status_code == 200
        response = await client.post('/' + research.CONTROL, json=request, headers=as_seat('B'))
        assert response.status_code == 403
        assert upstream.closed
    finally:
        await client.aclose()
        await pool.aclose()


async def test_revoke_before_raw_chunk_never_records_or_delivers_invocation(monkeypatch):
    pool, client, _, replies = setup(monkeypatch)
    client._transport.raise_app_exceptions = False
    book = pool.ledger(ACCOUNT)

    class Revoked(Upstream):
        async def stream(self):
            try:
                book.bind('A', 'b-3')
                yield ('data: ' + json.dumps(FIXTURE['start_frames'][0]) + '\n\n').encode()
            finally:
                self.closed = True

    source = Revoked(content_type='text/event-stream')
    replies['/' + SEND_PATH] = source
    try:
        response = await client.post('/' + SEND_PATH, json={}, headers=as_seat('A'))
        assert response.content == b''
        assert not book._research
        assert not book.scoped('A', 'b-3').research_relations('A')
        assert source.closed
    finally:
        await client.aclose()
        await pool.aclose()
