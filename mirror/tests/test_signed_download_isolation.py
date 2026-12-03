"""PB05: a reusable upstream signature is not visitor authorization."""
import pytest
from tests.final_harness import setup, Upstream
from tests.conftest import as_seat, ACCOUNT


async def test_signed_estuary_content_checks_file_before_worker(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('file-owned', 'A')
    path = '/backend-api/estuary/content'
    replies[path] = Upstream(b'synthetic image', 'image/png')
    try:
        query = '?id=file-owned&sig=synthetic&ts=123&fn=image.png&cid=opaque'
        owner = await client.get(path+query, headers=as_seat('A'))
        assert owner.status_code == 200 and owner.content == b'synthetic image'
        for method in ('GET', 'HEAD'):
            before = len(calls)
            other = await client.request(method, path+query, headers=as_seat('B'))
            assert other.status_code == 403
            assert len(calls) == before
        for malformed in ('?sig=synthetic', '?id=', '?id=file-owned&id=foreign', '?id=local-chatgpt:fake'):
            before = len(calls)
            assert (await client.get(path+malformed, headers=as_seat('A'))).status_code == 403
            assert len(calls) == before
    finally:
        await client.aclose()
        await pool.aclose()
