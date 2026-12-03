"""Observed search delta completion must debit only a delivered visible answer.

Real parser, SQLite and HTTP trial lifetime; synthetic remote SSE transport.
Metadata variants exercise safety semantics separately from envelope inheritance.
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

import test_tc_009_research_lifecycle as lifecycle
from gateway.generation import _Trial, _PaidUsage
from utils import entitlement_store, store, trials, usage_details

env = lifecycle.env
FIXTURE = json.loads((Path(__file__).resolve().parents[2] / 'fixtures/search_delta_completion.json').read_text())


def frames():
    result = deepcopy(FIXTURE['frames'])
    assert result.pop() == '[DONE]'
    return result


def event(frame):
    return ('data: '+json.dumps(frame)+'\n\n').encode()


@pytest.mark.parametrize('shape', ['inherited-patch', 'explicit-patch', 'plain'])
def test_third_successful_search_debits_once_through_real_http_lifetime(env, shape):
    env.frames = frames()
    if shape == 'explicit-patch':
        env.frames[-2].update(p='', o='patch')
    elif shape == 'plain':
        env.frames = [{'message': {'author': {'role': 'assistant'},
            'content': {'content_type': 'text', 'parts': ['Synthetic visible answer']},
            'status': 'finished_successfully', 'end_turn': True}}]
    for _ in range(2):
        assert trials.settle(trials.reserve(lifecycle.SEED), lifecycle.SEED)
    assert lifecycle.http()[0] == 200
    lifecycle.balance(3, 0)
    assert lifecycle.rows()[0].settlement == 'settled'
    assert lifecycle.http()[0] == 402
    lifecycle.balance(3, 0)
    assert env.submissions == 1


@pytest.mark.parametrize('failure', ['error-frame', 'disconnect', 'missing-completion'])
def test_failed_or_undelivered_search_preserves_third_opportunity(env, failure):
    env.frames = frames()
    for _ in range(2):
        assert trials.settle(trials.reserve(lifecycle.SEED), lifecycle.SEED)
    if failure == 'error-frame':
        env.frames.append({'type': 'error', 'error': {'code': 'synthetic-upstream-error'}})
    elif failure == 'missing-completion':
        env.frames = env.frames[:-2]
    if failure == 'disconnect':
        with pytest.raises((OSError, BaseExceptionGroup)):
            lifecycle.http(interrupt=True)
    else:
        assert lifecycle.http()[0] == 200
    lifecycle.balance(2, 0)
    assert lifecycle.rows()[0].settlement == 'released'


def test_paid_search_uses_same_inherited_patch_completion(env):
    store.create_order('paid-search-delta', lifecycle.EMAIL, 'plus-shared-1d', '2')
    assert store.activate_order('paid-search-delta', lifecycle.NOW+86400)
    entitlement = entitlement_store.sync_user_entitlements(lifecycle.EMAIL, now=lifecycle.NOW)['entitlements'][0]
    rid = usage_details.start(user_id=store.get_user_auth(lifecycle.EMAIL)['user_id'],
        entitlement_id=entitlement['entitlement_id'], account_id=env.aid, generation=1,
        generation_kind='search', now=lifecycle.NOW)
    observer = _PaidUsage(rid, 'search')
    for frame in frames():
        observer.observe(event(frame))
    observer.observe(b'data: [DONE]\n\n')
    observer.finish(True, None)
    observer.finish(True, None)
    with store._connect() as conn:
        assert conn.execute('SELECT outcome FROM usage_details WHERE request_id=?', (rid,)).fetchone()[0] == 'success'
        assert conn.execute('SELECT COUNT(*) FROM trial_reservations').fetchone()[0] == 0


def settle_metadata(initial, delta, *, terminal=True):
    reservation = trials.reserve(lifecycle.SEED)
    assert reservation
    observer = _Trial(reservation, lifecycle.SEED)
    observer.observe(event({'message': {'author': {'role': 'assistant'},
        'content': {'content_type': 'text', 'parts': ['Synthetic answer']},
        'status': 'finished_successfully', 'end_turn': True, 'metadata': initial}}))
    observer.observe(event(delta))
    if terminal:
        observer.observe(b'data: [DONE]\n\n')
    observer.finish(True)
    observer.finish(True)


@pytest.mark.parametrize('marker', [
    {'is_visually_hidden_from_conversation': True},
    {'invoked_resource': {'resource_uri': '/synthetic/internal'}},
    {'invoked_plugin': {'name': 'synthetic-internal'}}])
def test_metadata_append_cannot_erase_existing_internal_markers(env, marker):
    settle_metadata({**marker, 'is_complete': False},
                    {'p': '/message/metadata', 'o': 'append', 'v': {'is_complete': True}})
    lifecycle.balance(0, 0)


def test_metadata_append_preserves_previously_declared_completion(env):
    settle_metadata({'is_complete': True},
                    {'p': '/message/metadata', 'o': 'append', 'v': {'safe_urls': ['https://example.test']}})
    lifecycle.balance(1, 0)


@pytest.mark.parametrize('operation', ['replace', 'remove'])
def test_whole_metadata_replacement_or_removal_clears_prior_hidden_marker(env, operation):
    delta = {'p': '/message/metadata', 'o': operation}
    if operation == 'replace':
        delta['v'] = {'is_complete': True}
    settle_metadata({'is_visually_hidden_from_conversation': True, 'is_complete': False}, delta)
    lifecycle.balance(1, 0)


def test_replacing_metadata_does_not_retain_obsolete_completion_flag(env):
    settle_metadata({'is_complete': True},
                    {'p': '/message/metadata', 'o': 'replace', 'v': {'is_complete': False}})
    lifecycle.balance(0, 0)


def test_complete_search_without_done_does_not_debit(env):
    observer = _Trial(trials.reserve(lifecycle.SEED), lifecycle.SEED)
    for frame in frames():
        observer.observe(event(frame))
    observer.finish(True)
    lifecycle.balance(0, 0)
