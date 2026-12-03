"""Static transport fixtures must not send observability to a fake authority."""
import asyncio

import pytest
from curl_cffi.requests import AsyncSession

from mirror.observability import Reporter
from tests.test_multi import two, seat, KEY
from tests.test_ws import ws_app, ws_push_app
from tests.test_identity import wired
from tests.test_probe import two as probe_two


@pytest.fixture
def reporter_probe(monkeypatch):
    reporters = []
    invalid_attempts = []
    flushed = asyncio.Event()
    original_init = Reporter.__init__
    original_flush = Reporter.flush
    original_post = AsyncSession.post

    def capture(self, settings):
        original_init(self, settings)
        reporters.append(self)

    async def flush(self):
        await original_flush(self)
        flushed.set()

    async def no_invalid(self, url, *args, **kwargs):
        if url.startswith('http://carpool.invalid'):
            invalid_attempts.append(url)
        assert not url.startswith('http://carpool.invalid'), 'static fixture attempted external telemetry'
        return await original_post(self, url, *args, **kwargs)

    monkeypatch.setattr(Reporter, '__init__', capture)
    monkeypatch.setattr(Reporter, 'flush', flush)
    monkeypatch.setattr(AsyncSession, 'post', no_invalid)
    return reporters, flushed, invalid_attempts


async def test_static_two_fixture_disables_only_reporter_network(reporter_probe, two):
    reporters, flushed, invalid_attempts = reporter_probe
    base, pool, _ = two
    assert pool.template.carpool_origin == 'http://carpool.invalid'
    assert pool.template.carpool_key == KEY
    assert len(reporters) == 1
    reporter = reporters[0]
    assert reporter.settings.carpool_origin == ''
    assert reporter.settings.carpool_key == KEY
    assert reporter.settings is not pool.template
    async with AsyncSession() as client:
        response = await client.get(base + '/backend-api/conversations', headers=seat('seat-1'))
    assert response.status_code == 200
    await asyncio.wait_for(flushed.wait(), 1)
    assert not reporter.queue
    assert not invalid_attempts


async def test_all_static_invalid_fixtures_drain_without_external_post(
        reporter_probe, two, ws_app, ws_push_app, wired, probe_two):
    reporters, _, invalid_attempts = reporter_probe
    assert len(reporters) == 5
    assert all(r.settings.carpool_origin == '' for r in reporters)
    assert all(r.settings.carpool_key == KEY for r in reporters)
    # Every actual lifespan loop must consume a nonempty batch; do not replace
    # Reporter.flush/loop or make an empty-queue test pass vacuously.
    for reporter in reporters:
        reporter.add({'event': 'fixture.isolation.proof', 'seq': 1})
    async def drained():
        while any(r.queue for r in reporters):
            await asyncio.sleep(.01)
    await asyncio.wait_for(drained(), 1)
    assert not invalid_attempts
    # The business settings are still synthetic authorities, not disabled.
    for pool in [two[1], ws_push_app[1], wired[1], probe_two[1]]:
        assert pool.template.carpool_origin == 'http://carpool.invalid'
        assert pool.template.carpool_key == KEY
