from mirror import tab_binding
from mirror import public_tasks, seats
import pytest


def test_only_exact_owned_ready_upload_metadata_is_terminal(tmp_path):
    book = seats.SeatBook(str(tmp_path / 'book.json'))
    book.bind('pb-1', 'b-1')
    scoped = book.scoped('pb-1', 'b-1')
    scoped.claim('file-owned', 'pb-1')
    task = {'seat': 'pb-1', 'binding_id': 'b-1', 'file_ids': ['file-owned']}
    ready = {'id': 'file-owned', 'state': 'ready'}
    assert public_tasks.upload_finished(book, task, [ready])
    for metadata in ([], [{'id': 'foreign', 'state': 'ready'}],
                     [{'id': 'file-owned', 'state': 'processing'}], [{}]):
        assert not public_tasks.upload_finished(book, task, metadata)
    book.bind('pb-1', 'b-2')
    assert not public_tasks.upload_finished(book, task, [ready])


@pytest.mark.parametrize('path,body', [
    ('/backend-api/files/process_upload_stream', {'file_id': 'file-owned'}),
    ('/backend-api/files/upload_reservations/file-owned/claim_and_finish', {}),
])
async def test_processing_route_records_owned_reference_before_upstream(monkeypatch, path, body):
    import time
    from tests.final_harness import setup, Upstream
    from tests.conftest import ACCOUNT
    pool, client, calls, replies = setup(monkeypatch, managed_sessions=True, quota_off='all')
    events = []
    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account):
            return dict(owned={'file-owned': 'A@b-1'}, released={}, bindings={'A': 'b-1'}, counters=[])
        def _put(self, route, payload):
            events.append((route, payload))
        async def aclose(self): pass
    pool._sync = Sync()
    async def start(self, who, task_id, kind): return 'lease'
    monkeypatch.setattr(public_tasks.TaskClient, 'start', start)
    token, _ = seats.issue_pass(seats.pass_key(''), ACCOUNT, 'A', time.time()+300,
                               binding_id='b-1', grant_id='test-grant')
    def response():
        assert events[0][0] == 'tasks/observe-upload'
        assert events[0][1]['file_ids'] == ['file-owned']
        return Upstream(b'data: [DONE]\n\n', 'text/event-stream')
    replies[path] = response
    try:
        answer = await client.post(path, json=body, headers={'cookie': seats.COOKIE+'='+token, tab_binding.HEADER: tab_binding.binding(seats.pass_key(''), seats.read_pass(seats.pass_key(''), token))})
        assert answer.status_code == 200
        assert events[-1][0] == 'tasks/finish'
    finally:
        await client.aclose()
        await pool.aclose()

