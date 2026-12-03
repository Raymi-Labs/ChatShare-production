"""Opt-in raw shape diagnostics never publish payload values or arbitrary keys."""
import copy
import json
import logging

from mirror import research
from tests.test_final_research import FIXTURE, bound


def feed(scanner, frame):
    scanner.feed(('data: ' + json.dumps(frame) + '\n\n').encode())


def test_opt_in_missing_sessions_are_not_reported_as_matching(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv('MIRROR_RESEARCH_STRUCTURE', '1')
    _, a, _ = bound(tmp_path)
    frame = copy.deepcopy(FIXTURE['start_frames'][0])
    frame['message']['content'] = {'content_type': 'code', 'text': '{}', 'PRIVATE_UNKNOWN_KEY': 'PRIVATE_TEXT'}
    frame['message']['metadata']['chatgpt_sdk']['tool_response_metadata'] = {}
    with caplog.at_level(logging.INFO, logger='mirror.research.structure'):
        feed(research.CreationScanner(a, 'A'), {'v': frame})
    rows = [json.loads(r.message) for r in caplog.records if r.name == 'mirror.research.structure']
    assert len(rows) == 1
    assert rows[0]['match'] is False and rows[0]['sid'] is False
    assert rows[0]['why'] == 'session_metadata'
    assert rows[0]['ct'] == 'code'
    text = json.dumps(rows)
    for forbidden in ('PRIVATE_UNKNOWN_KEY', 'PRIVATE_TEXT', FIXTURE['parent_id'], FIXTURE['tool_message_id'], FIXTURE['session_id']):
        assert forbidden not in text
    assert not a.research_relations('A')


def test_diagnostics_default_off_and_bounded_when_enabled(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv('MIRROR_RESEARCH_STRUCTURE', raising=False)
    _, a, _ = bound(tmp_path)
    with caplog.at_level(logging.INFO, logger='mirror.research.structure'):
        feed(research.CreationScanner(a, 'A'), FIXTURE['start_frames'][0])
    assert not caplog.records
    monkeypatch.setenv('MIRROR_RESEARCH_STRUCTURE', '1')
    with caplog.at_level(logging.INFO, logger='mirror.research.structure'):
        scanner = research.CreationScanner(a, 'A')
        for _ in range(20):
            feed(scanner, FIXTURE['start_frames'][0])
    assert len(caplog.records) == 4


def test_unrelated_resource_never_emits_diagnostic(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv('MIRROR_RESEARCH_STRUCTURE', '1')
    _, a, _ = bound(tmp_path)
    frame = copy.deepcopy(FIXTURE['start_frames'][0])
    frame['message']['metadata']['invoked_resource']['resource_uri'] = 'PRIVATE_UNKNOWN_RESOURCE'
    with caplog.at_level(logging.INFO, logger='mirror.research.structure'):
        feed(research.CreationScanner(a, 'A'), frame)
    assert not caplog.records
