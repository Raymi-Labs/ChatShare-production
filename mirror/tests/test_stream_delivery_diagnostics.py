import asyncio

import pytest
from mirror.app import _send_stream

from mirror import observability, public_tasks


async def test_disconnect_keeps_producer_alive_and_counts_separate_delivery():
    resume = asyncio.Event()
    async def upstream():
        yield b'first'
        await resume.wait()
        yield b'last'
    summaries = []
    async def finished():
        summaries.append((stream.received_bytes, stream.yielded_bytes, stream.disconnected.is_set()))
    stream = public_tasks.DetachedStream(upstream(), on_finished=finished)
    reader = stream.__aiter__()
    assert await anext(reader) == b'first'
    await reader.aclose()
    resume.set()
    await asyncio.wait_for(stream.done.wait(), 1)
    assert summaries == [(9, 5, True)]
    assert stream.error is None


@pytest.mark.parametrize('complete', [False, True])
async def test_source_end_has_original_trace_and_no_body(capsys, complete):
    context = observability.Context(trace='a'*16, seat='synthetic-seat')
    token = observability.CURRENT.set(context)
    async def source():
        yield b'data: {"synthetic":"PRIVATE_BODY_MUST_NOT_APPEAR"}\n\n'
        if complete:
            yield b'data: [DONE]\n\n'
    try:
        try:
            async for _ in _send_stream(source(), lambda *_: None, 200):
                pass
        except Exception:
            assert not complete
    finally:
        observability.CURRENT.reset(token)
    output = capsys.readouterr().out
    assert 'stream.source_end' in output
    assert 'a'*16 in output
    assert 'PRIVATE_BODY_MUST_NOT_APPEAR' not in output


async def test_consumer_disconnect_is_a_cancel_not_an_upstream_failure():
    """A closed tab must not be counted as a failed send.

    The browser going away raises GeneratorExit (or CancelledError) at the
    generator's yield. Before the port it fell into `except BaseException` and
    was reported as `stream failed`, which diluted the real failure rate.
    """
    outcomes = []
    async def source():
        yield b'data: {"synthetic":1}\n\n'
        yield b'data: [DONE]\n\n'
    stream = _send_stream(source(), lambda ok, detail: outcomes.append((ok, detail)), 200)
    assert await anext(stream) == b'data: {"synthetic":1}\n\n'
    await stream.aclose()
    assert outcomes == [(False, 'downstream disconnected')]
