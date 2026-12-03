"""A dead byte-transfer process cannot leave a permanent capacity reservation."""
import os
import subprocess
import sys

import pytest


def test_transfer_journal_survives_process_death_and_replays_once(tmp_path):
    from mirror.public_transfers import Transfers
    path = tmp_path / 'transfers.json'
    program = '''import os,sys
from mirror.public_transfers import Transfers
Transfers(sys.argv[1]).begin('lease','task')
os._exit(23)
'''
    r = subprocess.run([sys.executable, '-c', program, str(path)], env=dict(os.environ, PYTHONPATH=os.getcwd()), timeout=10)
    assert r.returncode == 23
    calls = []
    Transfers(path).recover(lambda *args: calls.append(args))
    assert calls == [('lease', 'task', 'failed')]
    Transfers(path).recover(lambda *args: calls.append(args))
    assert len(calls) == 1


def test_transfer_finish_is_durable_before_journal_removal(tmp_path):
    from mirror.public_transfers import Transfers
    path = tmp_path / 'transfers.json'
    journal = Transfers(path)
    journal.begin('lease', 'task')
    def unavailable(*args): raise OSError('outbox unavailable')
    with pytest.raises(OSError): journal.finish('lease', 'task', 'completed', unavailable)
    calls = []
    Transfers(path).recover(lambda *args: calls.append(args))
    assert calls == [('lease', 'task', 'completed')]


def test_live_transfer_is_not_recovered_on_request_or_graceful_finish(tmp_path):
    from mirror.public_transfers import Transfers
    path = tmp_path / 'transfers.json'
    journal = Transfers(path)
    calls = []
    journal.begin('lease', 'task')
    assert calls == []
    journal.finish('lease', 'task', 'completed', lambda *args: calls.append(args))
    assert calls == [('lease','task','completed')]
    Transfers(path).recover(lambda *args: calls.append(args))
    assert len(calls) == 1


async def test_pool_start_replays_transfer_journal_before_recovery_loop(tmp_path, monkeypatch):
    from mirror.public_transfers import Transfers

    from tests.final_harness import setup
    pool, client, _, _ = setup(monkeypatch, managed_sessions=True, state_dir=str(tmp_path))
    path = tmp_path / 'public-transfers.json'
    Transfers(path).begin('lease', 'task')
    pool._public_transfers = Transfers(path)
    calls = []
    class Sync:
        async def start(self): pass
        def _put(self, route, payload): calls.append((route, payload))
        async def aclose(self): pass
    pool._sync = Sync()
    try:
        await pool.start()
        assert calls == [('tasks/finish', {'lease_id':'lease','task_id':'task','state':'failed'})]
        assert path.read_text() == '{}'
    finally:
        await client.aclose()
        await pool.aclose()

async def test_admin_interrupt_closes_stream_without_claiming_upstream_terminal():
    import asyncio

    from mirror.public_tasks import DetachedStream
    closed=asyncio.Event()
    async def source():
        try:
            yield b'first'
            await asyncio.Event().wait()
        finally:closed.set()
    async def interrupted():return True
    stream=DetachedStream(source(),interrupted=interrupted)
    await asyncio.wait_for(closed.wait(),4)
    await asyncio.wait_for(stream.done.wait(),1)
    assert isinstance(stream.error,asyncio.CancelledError)
