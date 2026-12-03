"""Bounded log work with a backlog; durable semantics remain the oracle."""
import json
import sqlite3

import pytest
from mirror.logbuffer import Buffer


def test_append_work_does_not_scan_the_backlog(tmp_path, monkeypatch):
    connect = sqlite3.connect
    work = {'steps': 0, 'bounded': False}

    def measured(*args, **kwargs):
        c = connect(*args, **kwargs)
        def progress():
            work['steps'] += 100
            return int(work['bounded'] and work['steps'] > 2000)
        c.set_progress_handler(progress, 100)
        return c

    monkeypatch.setattr(sqlite3, 'connect', measured)
    queue = Buffer(tmp_path / 'queue')
    with queue.connect() as c:
        c.executemany('INSERT INTO pending VALUES (?,?,0)',
                      [(str(i), json.dumps({'event': 'synthetic', 'detail': 'x' * 700}))
                       for i in range(5000)])
    work.update(steps=0, bounded=True)
    # SQL work budget does not depend on machine or disk speed. Appending to the
    # durable queue must not scan all prior traffic on the request event loop.
    queue.append(({'event': 'tail'}, False))
    assert len(queue) == 5001


def test_existing_queue_budget_survives_other_writer_ack_and_reopen(tmp_path, monkeypatch):
    path = tmp_path / 'legacy'
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE pending (id TEXT PRIMARY KEY,payload TEXT NOT NULL,span INTEGER NOT NULL)')
        c.execute('INSERT INTO pending VALUES (?,?,0)', ('old', '{"text":"汉字"}'))
    payload = json.dumps({'event': 'new'})
    monkeypatch.setenv('LOG_BUFFER_BYTES', str(len('{"text":"汉字"}'.encode()) + len(payload.encode())))
    queue = Buffer(path)
    queue.append(({'event': 'new'}, False))
    with pytest.raises(BufferError):
        queue.append(({'event': 'overflow'}, False))
    other = Buffer(path)
    other.ack(['old'])
    assert len(queue) == 1
    other.ack([i for i, _, _ in other.batch()])
    queue.append(({'event': 'new'}, False))
    assert len(Buffer(path)) == 1


def test_close_reopen_preserves_full_durable_queue(tmp_path):
    queue = Buffer(tmp_path / 'queue')
    queue.append(({'event': 'before'}, False))
    queue.close()
    queue.close()
    queue.append(({'event': 'after'}, True))
    assert [row['event'] for _, row, _ in queue.batch()] == ['before', 'after']
    with queue.connect() as c:
        assert c.execute('PRAGMA synchronous').fetchone()[0] == 2
        assert c.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
