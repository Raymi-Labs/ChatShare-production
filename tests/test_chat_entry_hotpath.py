"""Performance invariants with real SQLite; no upstream or private credentials."""
import time
from unittest.mock import Mock

from utils import configs, globals, store
from utils.antiban import bucket, state
from chatgpt import fp


def test_bound_routing_does_not_open_one_database_per_account(db, monkeypatch):
    tokens = [f'load-{i}' for i in range(80)]
    for token in tokens:
        store.upsert_account(token, real_email=token+'@example.invalid', status='healthy')
    monkeypatch.setattr(configs, 'enable_antiban', True)
    monkeypatch.setattr(globals, 'antiban_bucket', {'buckets': {'b': {'accounts': tokens}},
                                                  'account_index': dict.fromkeys(tokens, 'b')})
    assert bucket.assign_account(tokens[0]) == 'b'
    connect = Mock(wraps=store._connect)
    monkeypatch.setattr(store, '_connect', connect)
    for _ in range(4):
        assert bucket.assign_account(tokens[0]) == 'b'
    assert connect.call_count <= 4, 'Stable routes must not reconnect for every inventory credential'


def test_identity_cache_observes_external_update_delete_and_rotation(db):
    for token in ('a', 'b'):
        store.upsert_account(token, real_email='same@example.invalid')
    original = state.key('a')
    assert state.key('b') == original
    # Independent writer, not a cache-aware helper.
    with store._connect() as conn:
        conn.execute("UPDATE accounts SET real_email='different@example.invalid' WHERE token='b'")
    assert state.key('b') != original
    assert store.rename_account('a', 'rotated')
    assert state.key('rotated') == original
    assert state.key('a') == original  # Already-admitted contexts retain protection identity.
    store.delete_account('rotated')
    assert state.key('rotated') == original
    store.upsert_account('rotated', real_email='replacement@example.invalid')
    assert state.key('rotated') != original


def test_unchanged_fingerprint_does_not_write_database(monkeypatch):
    record = {'user-agent': 'Mozilla/5.0 Chrome/124.0.0.0 Safari/537.36',
              'impersonate': 'chrome124', 'proxy_url': 'http://bound.invalid',
              'oai-device-id': 'device', 'oai-session-id': 'session'}
    monkeypatch.setattr(globals, 'fp_map', {'account': record})
    monkeypatch.setattr(fp, 'get_bound_proxy', lambda _: 'http://bound.invalid')
    monkeypatch.setattr(configs, 'user_agents_list', [])
    save = Mock()
    monkeypatch.setattr(globals, 'persist_fp_token', save)
    for _ in range(10):
        assert fp.get_fp('account')['proxy_url'] == 'http://bound.invalid'
    assert save.call_count == 0
    monkeypatch.setattr(fp, 'get_bound_proxy', lambda _: 'http://new.invalid')
    assert fp.get_fp('account')['proxy_url'] == 'http://new.invalid'
    assert save.call_count == 1


def test_cached_public_fingerprint_does_not_generate_a_new_browser(monkeypatch):
    monkeypatch.setattr(fp, '_static_fp_cache', {'user-agent': 'cached', 'impersonate': 'chrome124'})
    monkeypatch.setattr(fp, '_static_fp_cache_at', time.time())
    generate = Mock(side_effect=AssertionError('A public cache hit must not regenerate a fingerprint'))
    monkeypatch.setattr(fp.ua_generator, 'generate', generate)
    assert fp.get_fp('')['user-agent'] == 'cached'
    assert generate.call_count == 0
