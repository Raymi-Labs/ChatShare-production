import json

import pytest
from mirror.history_projection import normal_page, query

from tests.test_history_normal_projection import FLAGS, mixed_source


@pytest.mark.parametrize('offset,expected', [(0, ['c3']), (1, ['c1']), (2, ['c-new']), (3, [])])
def test_complete_mixed_raw_origin_projection_then_page(offset, expected):
    target = query(FLAGS + f'&exclude_conversation_origin=tpp&offset={offset}&limit=1')
    result = json.loads(normal_page(json.dumps(mixed_source()).encode(), target))
    assert [r['id'] for r in result['items']] == expected
    assert result['total'] == 3


@pytest.mark.parametrize('change', [
    {'total': 5}, {'total': True}, {'offset': 1}, {'limit': 2},
    {'has_missing_conversations': True}, {'unknown_envelope': []},
])
def test_raw_proof_refuses_partial_or_invalid_metadata(change):
    raw = mixed_source() | change
    target = query(FLAGS + '&exclude_conversation_origin=tpp&offset=0&limit=20')
    assert normal_page(json.dumps(raw).encode(), target) is None


@pytest.mark.parametrize('origin', ['MISSING', 'future', 0, False, {}, []])
def test_origin_must_be_present_and_known(origin):
    raw = mixed_source()
    if origin == 'MISSING':
        raw['items'][0].pop('conversation_origin')
    else:
        raw['items'][0]['conversation_origin'] = origin
    target = query(FLAGS + '&exclude_conversation_origin=tpp&offset=0&limit=20')
    assert normal_page(json.dumps(raw).encode(), target) is None


@pytest.mark.parametrize('suffix', [
    '&conversation_origin=tpp', '&exclude_conversation_origin=chat', '&query=secret',
    '&limit=1', '&offset=-1', '&offset=0&offset=1',
])
def test_unknown_or_duplicate_query_is_not_aliased(suffix):
    assert query(FLAGS + '&offset=0&limit=20' + suffix) is None
