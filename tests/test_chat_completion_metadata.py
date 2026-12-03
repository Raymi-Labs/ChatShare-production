"""Real ordinary-chat stream shape: terminal patch can omit is_complete."""
import json
from types import SimpleNamespace

import pytest

from gateway.generation import _DurableTrial, _PaidUsage
from utils import experience_tasks, usage_details


def event(value):
    return ('data: ' + json.dumps(value) + '\n\n').encode()


def complete(observer, *, marker=None, hidden=False, recipient='all', content_type='text'):
    metadata = {'model_slug': 'synthetic', 'is_visually_hidden_from_conversation': hidden}
    if marker is not None:
        metadata['is_complete'] = marker
    observer.observe(event({'message': {'author': {'role': 'assistant'},
        'status': 'in_progress', 'end_turn': False, 'recipient': recipient,
        'content': {'content_type': content_type, 'parts': ['hello']}, 'metadata': metadata}}))
    # Captured Pro Chat patch has completion fields; metadata only adds these
    # ordinary values, without the explicit research report completion marker.
    observer.observe(event({'p': '', 'o': 'patch', 'v': [
        {'p': '/message/status', 'o': 'replace', 'v': 'finished_successfully'},
        {'p': '/message/end_turn', 'o': 'replace', 'v': True},
        {'p': '/message/metadata', 'o': 'append', 'v': {'search_result_groups': [], 'can_save': True}},
    ]}))
    observer.observe(event({'type': 'message_stream_complete'}))
    observer.observe(b'data: [DONE]\n\n')


def test_paid_chat_without_research_completion_marker_records_success(monkeypatch):
    results = []
    monkeypatch.setattr(usage_details, 'finish', lambda *a, **kw: results.append((a, kw)))
    observer = _PaidUsage('synthetic', 'chat')
    complete(observer)
    observer.finish(True, None)
    assert results[0][1]['outcome'] == 'success'


@pytest.mark.parametrize('kind,expected', [('chat', True), ('research', False)])
def test_trial_completion_uses_actual_task_kind(monkeypatch, kind, expected):
    delivered = []
    monkeypatch.setattr(experience_tasks, 'get_task', lambda _: SimpleNamespace(kind=kind, submission_count=1, upstream_task_id=None))
    monkeypatch.setattr(experience_tasks, 'acquire_lease', lambda *a, **kw: 'lease')
    monkeypatch.setattr(experience_tasks, 'observe', lambda *a, **kw: None)
    monkeypatch.setattr(experience_tasks, 'release_lease', lambda *a: None)
    monkeypatch.setattr(experience_tasks, 'fail', lambda *a, **kw: None)
    monkeypatch.setattr(experience_tasks, 'finish_delivery', lambda *a, **kw: delivered.append(kw['complete']))
    observer = _DurableTrial('res', 'seed', 'attempt')
    complete(observer)
    observer.finish(True)
    observer.finish(True)
    assert delivered == ([True] if expected else [])


@pytest.mark.parametrize('kwargs', [dict(marker=False), dict(hidden=True), dict(recipient='web.run'), dict(content_type='thoughts')])
def test_ordinary_chat_still_rejects_explicit_incomplete_and_internal_frames(kwargs):
    observer = _PaidUsage('synthetic', 'chat')
    complete(observer, **kwargs)
    assert not observer.assistant_complete


def test_trial_disconnected_complete_chat_is_not_charged(monkeypatch):
    delivered, failed = [], []
    monkeypatch.setattr(experience_tasks, 'get_task', lambda _: SimpleNamespace(kind='chat', submission_count=1, upstream_task_id=None))
    monkeypatch.setattr(experience_tasks, 'acquire_lease', lambda *a, **kw: 'lease')
    monkeypatch.setattr(experience_tasks, 'observe', lambda *a, **kw: None)
    monkeypatch.setattr(experience_tasks, 'release_lease', lambda *a: None)
    monkeypatch.setattr(experience_tasks, 'fail', lambda *a, **kw: failed.append(kw['reason']))
    monkeypatch.setattr(experience_tasks, 'finish_delivery', lambda *a, **kw: delivered.append(True))
    observer = _DurableTrial('res', 'seed', 'attempt')
    complete(observer)
    observer.finish(False)
    assert not delivered
    assert failed == ['delivery_interrupted']
