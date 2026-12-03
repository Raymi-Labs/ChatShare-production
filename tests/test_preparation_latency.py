"""Latency regressions through real cache functions, synthetic upstream only."""
import asyncio
import time

from conftest import build_access_token
from gateway import chat_preparation as prep, frontend_sync as fs
from utils import store


async def test_prepare_reuses_fresh_cache_and_coalesces_expired_reads(monkeypatch):
    token = build_access_token()
    calls = []
    def fetch(*args, **kwargs):
        calls.append(1)
        time.sleep(.02)
        return {'html':'<html><script src="/assets/mock.js"></script></html>',
                'session':{'accessToken':token}, 'cookies':{'c':'synthetic'}}
    monkeypatch.setattr(fs, '_template_cache', {})
    monkeypatch.setattr(fs, '_inflight', {})
    monkeypatch.setattr(fs, '_credentials', lambda *a: {'c':'synthetic'})
    monkeypatch.setattr(fs, '_fetch_official_html_sync', fetch)
    monkeypatch.setattr(store, 'get_account_snapshot', lambda **kw: None)
    monkeypatch.setattr(prep, 'live_account', lambda *a: (token, 'https://plus.example.test'))
    monkeypatch.setattr(prep, 'get_fp', lambda *a: {})
    await fs.get_frontend_template(token, token, {})
    calls.clear()
    for _ in range(2):
        assert (await prep.prepare('sid', 'promotion-plus', {}))['assets']
    assert len(calls) == 0, 'Fresh preparation must not force upstream HTML fetches'
    for entry in fs._template_cache.values():
        entry['at'] -= 61
    await asyncio.gather(*(prep.prepare('sid', 'promotion-plus', {}) for _ in range(4)))
    assert len(calls) == 1, 'Concurrent expired preparations must share one refresh'


async def test_prewarm_slow_account_does_not_block_other_slots(monkeypatch):
    now = time.monotonic()
    entries = {str(i): {'req_token': str(i), 'at':now-50-i, 'last_used':now,
                       'session':{'accessToken':'synthetic'}, 'fingerprint':{}}
               for i in range(4)}
    monkeypatch.setattr(fs, '_template_cache', entries)
    monkeypatch.setattr(fs, '_PREWARM_JITTER_SECONDS', 0)
    active = peak = 0
    completed = []
    release = asyncio.Event()
    async def fetch(token, *args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if token == '3':
                await asyncio.wait_for(release.wait(), 1)
            else:
                await asyncio.sleep(.01)
                completed.append(token)
                if len(completed) == 3:
                    release.set()
        finally:
            active -= 1
    monkeypatch.setattr(fs, 'get_frontend_template', fetch)
    result = await fs.warm_cached_frontends()
    assert result == {'considered':4, 'warmed':4, 'failed':0}
    assert peak == 2, 'Prewarm must have bounded concurrency, not a serial convoy'


async def test_failed_prewarm_does_not_starve_unattempted_accounts(monkeypatch):
    now = time.monotonic()
    entries = {str(i): {'req_token':str(i), 'at':now-100-i, 'last_used':now,
                       'session':{'accessToken':'synthetic'}, 'fingerprint':{}}
               for i in range(6)}
    monkeypatch.setattr(fs, '_template_cache', entries)
    monkeypatch.setattr(fs, '_PREWARM_JITTER_SECONDS', 0)
    calls = []
    async def fetch(token, *args, **kwargs):
        calls.append(token)
        raise fs.FrontendSessionError('synthetic failure')
    monkeypatch.setattr(fs, 'get_frontend_template', fetch)
    await fs.warm_cached_frontends()
    await fs.warm_cached_frontends()
    assert len(set(calls)) == 6, 'Failed oldest entries must not monopolize each tick'


def test_early_response_lifetime_in_background_browser(tmp_path):
    import subprocess
    from pathlib import Path
    from gateway.chat_ui_policy import inject_chat_ui_policy
    document = tmp_path / 'page.html'
    document.write_text(inject_chat_ui_policy('<html><head></head><body></body></html>',
                                             preparation_context='a'*64))
    script = Path(__file__).with_name('preparation_expiry_browser.cjs')
    result = subprocess.run(['node', str(script), str(document)], capture_output=True, text=True, timeout=100)
    assert result.returncode == 0, result.stdout + result.stderr


def test_dashboard_preparation_budget_in_background_browser():
    import subprocess
    from pathlib import Path
    result = subprocess.run(['node', str(Path(__file__).with_name('dashboard_preparation_budget.cjs'))],
                            capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr


def test_free_preparation_never_allocates_or_replaces_a_mount(db, monkeypatch):
    import pytest
    from fastapi import HTTPException
    from utils import configs, free_access
    from test_memory_fixture_support import prepared_memory_off
    now = int(time.time())
    db.create_user_with_trial('prepare@example.test', password_hash='synthetic', seed='prepare-seed', status='active', trial_tier='plus', trial_total=3)
    db.create_user_session('prepare-device', 'prepare@example.test', now=now, expires_at=now+3600)
    monkeypatch.setattr(configs, 'chat_hosts', {'free':'free.example.test'})
    for token in ('free-original', 'free-other'):
        db.upsert_account(token, status='healthy', plan_type='free')
        prepared_memory_off(token, now=now)
    uid = db.get_user_auth('prepare@example.test')['user_id']
    origins = {'free':'https://free.example.test'}
    with pytest.raises(HTTPException):
        prep.live_account('prepare-device', 'free', origins)
    with db._connect() as conn:
        assert free_access.read(conn, uid) is None
        mount = free_access.live(conn, uid, now, new_entry=True)
    assert mount
    token, _ = prep.live_account('prepare-device', 'free', origins)
    db.upsert_account(token, status='disabled', plan_type='free')
    with pytest.raises(HTTPException):
        prep.live_account('prepare-device', 'free', origins)
    with db._connect() as conn:
        assert free_access.read(conn, uid) == mount, 'Speculative preparation changed execution identity'
