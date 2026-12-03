"""PB08: real site HTTP/SQLite and mirror durable outbox, synthetic upstream.

Run with both V3 services' dependencies installed. Only the upstream history
reader is substituted; task admission, ownership, replay and sweep are real.
"""
import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from carpool.public_web import build

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


@asynccontextmanager
async def serve(app):
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0,
                                         log_level='error', access_log=False))
    runner = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if runner.done():
                    await runner
                    raise RuntimeError('Site did not start')
                await asyncio.sleep(.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f'http://127.0.0.1:{port}'
    finally:
        server.should_exit = True
        await asyncio.wait_for(runner, 5)


@pytest.mark.parametrize('terminal', [False, True])
@pytest.mark.parametrize('history_shape', ['exact_message', 'descendant'])
async def test_restart_outbox_and_recovery_fence_real_sweeper(db, at, tmp_path, monkeypatch, terminal, history_shape):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'mirror'))
    from mirror.ledger_sync import LedgerSync
    from mirror.public_tasks import TaskClient, reconcile_once
    from mirror.seats import SeatBook

    with clock.frozen(at):
        add_account(db)
        visitor = db.write_now(lambda c: pb.create_visitor_on(c, at))
        lease = db.write_now(lambda c: pb.acquire_on(c, visitor, 'plus', at))
        ticket = db.write_now(lambda c: pb.issue_on(c, visitor, lease.lease_id, at))
        db.write_now(lambda c: pb.consume_on(c, ticket, at))
        who = SimpleNamespace(grant_id=ticket, account_id=lease.account_id,
                              seat=lease.seat, binding_id=lease.binding_id)
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
        outbox = tmp_path / 'outbox.json'
        book_path = tmp_path / 'book.json'
        async with serve(app) as origin:
            sync = LedgerSync(origin, 'synthetic-key', str(outbox))
            try:
                client = TaskClient(sync)
                assert await client.start(who, 'accepted-task', 'chat') == lease.lease_id
                # A separate mirror producer dies without any close/finally or
                # HTTP delivery. Actual fsync'd claims/references must replay.
                program = '''import json,os,sys
from mirror.ledger_sync import LedgerSync
from mirror.public_tasks import TaskClient
from mirror.seats import SeatBook
p=json.load(sys.stdin)
s=LedgerSync(p['origin'],'synthetic-key',p['outbox'])
b=SeatBook(p['book'],on_claim=lambda seat,cid:s.claim(p['account'],seat,cid))
b.bind(p['seat'],p['binding'])
assert b.scoped(p['seat'],p['binding']).claim('owned-chat',p['seat'])
TaskClient(s).observe_chat(p['lease'],'accepted-task','owned-chat','assistant-reply')
os._exit(23)
'''
                env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / 'mirror'))
                process = await asyncio.create_subprocess_exec(sys.executable, '-c', program,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
                payload = dict(origin=origin, outbox=str(outbox), book=str(book_path),
                               account=lease.account_id, seat=lease.seat, binding=lease.binding_id, lease=lease.lease_id)
                _, errors = await asyncio.wait_for(process.communicate(json.dumps(payload).encode()), 10)
                assert process.returncode == 23, errors.decode()
            finally:
                await sync.aclose()
            assert db.read_now(pb.pending_tasks_on) == []
            assert outbox.exists() and 'tasks/observe-chat' in outbox.read_text()

        # Site and mirror objects restart; queued claims precede task references.
        clock.advance(901)
        assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
        async with serve(app) as origin:
            replay = LedgerSync(origin, 'synthetic-key', str(outbox))
            try:
                await asyncio.wait_for(replay._queue.join(), 5)
                assert outbox.read_text() == '[]'
                assert len(db.read_now(pb.pending_tasks_on)) == 1
                restored = SeatBook(str(book_path))

                async def worker(account_id):
                    assert account_id == lease.account_id
                    return object()

                async def history(_worker, conversation_id):
                    assert conversation_id == 'owned-chat'
                    if history_shape == 'descendant':
                        return {'conversation_id': conversation_id, 'mapping': {
                            'start': {'parent': 'user', 'message': {
                                'id': 'assistant-reply', 'author': {'role': 'assistant'},
                                'status': 'finished_successfully', 'end_turn': False}},
                            'final': {'parent': 'start', 'message': {
                                'id': 'final-reply', 'author': {'role': 'assistant'},
                                'status': 'finished_successfully' if terminal else 'in_progress',
                                'end_turn': terminal}},
                            'sibling': {'parent': 'user', 'message': {
                                'id': 'other-turn', 'author': {'role': 'assistant'},
                                'status': 'finished_successfully', 'end_turn': True}}}}
                    return {'conversation_id': conversation_id, 'messages': [
                        {'id': 'other-turn', 'author': {'role': 'assistant'},
                         'status': 'finished_successfully', 'end_turn': True},
                        {'id': 'assistant-reply', 'author': {'role': 'assistant'},
                         'status': 'finished_successfully' if terminal else 'in_progress',
                         'end_turn': terminal}]}

                monkeypatch.setattr('mirror.public_tasks.read_chat_history', history)
                pool = SimpleNamespace(_sync=replay, worker=worker, ledger=lambda _: restored)
                await reconcile_once(pool)
                await asyncio.wait_for(replay._queue.join(), 5)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                clock.advance(899)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                clock.advance(1)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == int(terminal)
                clock.advance(1)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                assert len(db.read_now(pb.pending_tasks_on)) == int(not terminal)
            finally:
                await replay.aclose()


async def test_upload_reference_replays_and_polls_owned_file_only(db, at, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'mirror'))
    from mirror.ledger_sync import LedgerSync
    from mirror.public_tasks import TaskClient, reconcile_once
    from mirror.seats import SeatBook

    from mirror import public_tasks
    assert Path(public_tasks.__file__).resolve() == Path(__file__).resolve().parents[2] / 'mirror/mirror/public_tasks.py'
    recovery_now = [100.0]
    # Isolate the recovery monotonic clock; freezing global time would also
    # freeze asyncio deadlines and the real HTTP/outbox lifecycle.
    monkeypatch.setattr(public_tasks, 'time', SimpleNamespace(monotonic=lambda: recovery_now[0]))
    with clock.frozen(at):
        add_account(db)
        visitor = db.write_now(lambda c: pb.create_visitor_on(c, at))
        lease = db.write_now(lambda c: pb.acquire_on(c, visitor, 'plus', at))
        ticket = db.write_now(lambda c: pb.issue_on(c, visitor, lease.lease_id, at))
        db.write_now(lambda c: pb.consume_on(c, ticket, at))
        who = SimpleNamespace(grant_id=ticket, account_id=lease.account_id, seat=lease.seat, binding_id=lease.binding_id)
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
        async with serve(app) as origin:
            sync = LedgerSync(origin, 'synthetic-key', str(tmp_path / 'upload-outbox.json'))
            try:
                client = TaskClient(sync)
                await client.start(who, 'upload-processing', 'upload')
                # Kill the producer after durable file ownership/reference writes,
                # before any delivery. Reopen both book and outbox as after restart.
                await sync.aclose()
                program = """import json,os,sys
from mirror.ledger_sync import LedgerSync
from mirror.public_tasks import TaskClient
from mirror.seats import SeatBook
p=json.load(sys.stdin)
s=LedgerSync(p['origin'],'synthetic-key',p['outbox'])
b=SeatBook(p['book'],on_claim=lambda seat,cid:s.claim(p['account'],seat,cid))
b.bind(p['seat'],p['binding'])
assert b.scoped(p['seat'],p['binding']).claim('file-owned',p['seat'])
TaskClient(s).observe_upload(p['lease'],'upload-processing',['file-owned'])
os._exit(23)
"""
                env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / 'mirror'))
                process = await asyncio.create_subprocess_exec(sys.executable, '-c', program,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
                payload = dict(origin=origin, outbox=str(tmp_path / 'upload-outbox.json'),
                               book=str(tmp_path / 'book.json'), account=lease.account_id,
                               seat=lease.seat, binding=lease.binding_id, lease=lease.lease_id)
                _, errors = await asyncio.wait_for(process.communicate(json.dumps(payload).encode()), 10)
                assert process.returncode == 23, errors.decode()
                clock.advance(901)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                sync = LedgerSync(origin, 'synthetic-key', str(tmp_path / 'upload-outbox.json'))
                book = SeatBook(str(tmp_path / 'book.json'))
                await asyncio.wait_for(sync._queue.join(), 5)
                assert db.read_now(pb.pending_tasks_on)[0]['file_ids'] == ['file-owned']
                async def worker(_):
                    return object()
                observed = []
                metadata = {'id': 'file-owned', 'state': 'processing'}
                async def read(_worker, file_id):
                    observed.append(file_id)
                    return metadata
                monkeypatch.setattr('mirror.public_tasks.read_upload_metadata', read)
                pool = SimpleNamespace(_sync=sync, worker=worker, ledger=lambda _: book)
                clock.advance(901)
                await reconcile_once(pool)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                metadata['state'] = 'ready'
                recovery_now[0] += 89
                await reconcile_once(pool)
                await asyncio.wait_for(sync._queue.join(), 5)
                assert observed == ['file-owned']
                assert len(db.read_now(pb.pending_tasks_on)) == 1
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                recovery_now[0] += 1
                await reconcile_once(pool)
                await asyncio.wait_for(sync._queue.join(), 5)
                assert db.read_now(pb.pending_tasks_on) == []
                assert observed == ['file-owned', 'file-owned']
                clock.advance(899)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                clock.advance(1)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 1
                clock.advance(1)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
            finally:
                await sync.aclose()


async def test_stopped_research_reconciles_and_reclaims_through_real_protocol(db, at, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'mirror'))
    from mirror.ledger_sync import LedgerSync
    from mirror.public_tasks import TaskClient, reconcile_once
    from mirror.seats import SeatBook

    from mirror import research
    with clock.frozen(at):
        add_account(db)
        visitor = db.write_now(lambda c: pb.create_visitor_on(c, at))
        lease = db.write_now(lambda c: pb.acquire_on(c, visitor, 'plus', at))
        ticket = db.write_now(lambda c: pb.issue_on(c, visitor, lease.lease_id, at))
        db.write_now(lambda c: pb.consume_on(c, ticket, at))
        who = SimpleNamespace(grant_id=ticket, account_id=lease.account_id, seat=lease.seat, binding_id=lease.binding_id)
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
        async with serve(app) as origin:
            sync = LedgerSync(origin, 'synthetic-key', str(tmp_path / 'research-outbox.json'))
            try:
                client = TaskClient(sync)
                await client.start(who, 'research-task', 'chat')
                book = SeatBook(str(tmp_path / 'book.json'), on_claim=lambda seat, cid: sync.claim(lease.account_id, seat, cid))
                book.bind(lease.seat, lease.binding_id)
                scoped = book.scoped(lease.seat, lease.binding_id)
                scoped.claim('research-parent', lease.seat)
                scoped.record_research(lease.seat, 'research-parent', 'tool', 'session')
                client.observe(lease.lease_id, 'research-task', 'research-parent', 'tool')
                await asyncio.wait_for(sync._queue.join(), 5)
                history = {'conversation_id':'research-parent','messages':[{
                    'id':'tool','author':{'role':'tool'},'status':'finished_successfully',
                    'content':{'text':json.dumps({'session_id':'session'})},
                    'metadata':{'invoked_resource':{'resource_uri':research.APP},'chatgpt_sdk':{
                        'tool_response_metadata':{'async_task_conversation_id':'session'},
                        'widget_state':json.dumps({'status':'user_stopped','research_stopped_at':'2026-10-19T20:10:38Z'})}}}]}
                async def worker(_): return object()
                async def read(_worker, cid):
                    assert cid == 'research-parent'
                    return history
                monkeypatch.setattr('mirror.public_tasks.read_research_history', read)
                clock.advance(901)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                await reconcile_once(SimpleNamespace(_sync=sync, worker=worker, ledger=lambda _: book))
                await asyncio.wait_for(sync._queue.join(), 5)
                assert db.read_now(lambda c: c.execute("SELECT state FROM pb_tasks WHERE task_id='research-task'").fetchone()[0]) == 'cancelled'
                clock.advance(899)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                clock.advance(1)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 1
                clock.advance(1)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
            finally:
                await sync.aclose()


async def test_dead_binary_transfer_releases_through_real_http_outbox(db, at, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'mirror'))
    from mirror.ledger_sync import LedgerSync
    from mirror.public_tasks import TaskClient
    from mirror.public_transfers import Transfers
    with clock.frozen(at):
        add_account(db)
        visitor = db.write_now(lambda c: pb.create_visitor_on(c, at))
        lease = db.write_now(lambda c: pb.acquire_on(c, visitor, 'plus', at))
        ticket = db.write_now(lambda c: pb.issue_on(c, visitor, lease.lease_id, at))
        db.write_now(lambda c: pb.consume_on(c, ticket, at))
        who = SimpleNamespace(grant_id=ticket, account_id=lease.account_id, seat=lease.seat, binding_id=lease.binding_id)
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
        async with serve(app) as origin:
            sync = LedgerSync(origin, 'synthetic-key', str(tmp_path / 'outbox.json'))
            try:
                client = TaskClient(sync)
                await client.start(who, 'binary-task', 'upload')
                program = '''import os,sys
from mirror.public_transfers import Transfers
Transfers(sys.argv[1]).begin(sys.argv[2],'binary-task')
os._exit(23)
'''
                env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / 'mirror'))
                path = tmp_path / 'transfers.json'
                process = await asyncio.create_subprocess_exec(sys.executable, '-c', program, str(path), lease.lease_id, env=env)
                assert await asyncio.wait_for(process.wait(), 10) == 23
                clock.advance(901)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
                Transfers(path).recover(client.finish)
                await asyncio.wait_for(sync._queue.join(), 5)
                assert db.read_now(lambda c: c.execute("SELECT state FROM pb_tasks WHERE task_id='binary-task'").fetchone()[0]) == 'failed'
                clock.advance(900)
                assert db.write_now(lambda c: pb.sweep_on(c, clock.now())) == 1
            finally:
                await sync.aclose()
