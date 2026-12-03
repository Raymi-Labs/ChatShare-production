"""Cache persistence and account erasure cannot race to recreate private rows."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
import pytest
from gateway import user
from utils import globals, store, usage

NOW = 2_000_000_000
SEED = 'cache-race-seed'

@pytest.fixture
def pending(db, monkeypatch):
    monkeypatch.setattr(globals, '_deleted_user_seeds', set(), raising=False)
    monkeypatch.setattr(usage, '_deleted_seeds', set())
    monkeypatch.setattr(globals, 'seed_map', {SEED: {'token': 'synthetic', 'conversations': ['private']}})
    monkeypatch.setattr(globals, 'conversation_map', {'private': {'title': 'private'}})
    store.upsert_user_auth('cache@example.test', seed=SEED, status='pending_deletion')
    store.upsert_user(SEED, status='trial')
    with store._connect() as conn:
        conn.execute('UPDATE user_auth SET deletion_due_at=?', (NOW,))

@pytest.mark.parametrize('persist,write', [
    ('persist_seed_map', 'upsert_user'), ('persist_conversation_map', 'upsert_conversation'),
    ('persist_seed', 'upsert_user'), ('persist_conversation', 'upsert_conversation'),
])
def test_purge_waits_for_inflight_cache_persistence(pending, monkeypatch, persist, write):
    writing, release, purge_started = Event(), Event(), Event()
    real_write = getattr(store, write)
    def delayed(*args, **kwargs):
        writing.set()
        assert release.wait(5)
        return real_write(*args, **kwargs)
    monkeypatch.setattr(store, write, delayed)
    def purge():
        purge_started.set()
        return user.purge_deleted_accounts(now=NOW)
    args = (SEED, 'private') if persist == 'persist_conversation' else ((SEED,) if persist == 'persist_seed' else ())
    with ThreadPoolExecutor(max_workers=2) as pool:
        flushing = pool.submit(getattr(globals, persist), *args)
        assert writing.wait(5)
        deleting = pool.submit(purge)
        assert purge_started.wait(5)
        try:
            with pytest.raises(TimeoutError):
                deleting.result(timeout=.1)
        finally:
            release.set()
        flushing.result(timeout=5)
        assert deleting.result(timeout=5) == 1
    assert store.get_user(SEED) is None
    with store._connect() as conn:
        assert conn.execute('SELECT count(*) FROM conversations WHERE seed=?', (SEED,)).fetchone()[0] == 0


def test_late_request_cannot_persist_a_deleted_cache_entry(pending):
    user.purge_deleted_accounts(now=NOW)
    globals.seed_map[SEED] = {'token': 'synthetic', 'conversations': ['late']}
    globals.conversation_map['late'] = {'title': 'late response'}
    globals.persist_seed_map()
    globals.persist_seed(SEED)
    globals.persist_conversation_map()
    globals.persist_conversation(SEED, 'late')
    assert store.get_user(SEED) is None
    with store._connect() as conn:
        assert conn.execute('SELECT count(*) FROM conversations WHERE seed=?', (SEED,)).fetchone()[0] == 0
