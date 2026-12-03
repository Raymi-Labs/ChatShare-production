"""A measured cancellation endpoint must never stop another visitor's work."""
import pytest
from tests.final_harness import setup, Upstream
from tests.conftest import as_seat, ACCOUNT


async def test_owned_stop_reaches_upstream_but_foreign_and_malformed_never_do(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('owned', 'A')
    path = '/backend-api/stop_conversation'
    replies[path] = Upstream(b'{"success":true}')
    try:
        answer = await client.post(path, json={'conversation_id':'owned'}, headers=as_seat('A'))
        assert answer.status_code == 200
        for body in ({'conversation_id':'owned'}, {}, {'conversation_id':None},
                     {'conversation_id':'local-chatgpt:invented'}, {'conversation_id':['owned']}):
            n = len(calls)
            denied = await client.post(path, json=body, headers=as_seat('B'))
            assert denied.status_code == 403
            assert len(calls) == n
        for method in ('GET', 'DELETE', 'PATCH'):
            n = len(calls)
            assert (await client.request(method, path, json={'conversation_id':'owned'}, headers=as_seat('A'))).status_code == 403
            assert len(calls) == n
        n = len(calls)
        assert (await client.post(path+'?conversation_id=foreign', json={'conversation_id':'owned'}, headers=as_seat('A'))).status_code == 403
        assert len(calls) == n
    finally:
        await client.aclose()
        await pool.aclose()
