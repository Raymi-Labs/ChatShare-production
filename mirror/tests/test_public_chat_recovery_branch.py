"""Recover a tool-using turn from upstream's authoritative parent graph."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from mirror import public_tasks, seats


@pytest.fixture
def history_case(tmp_path):
    book = seats.SeatBook(str(tmp_path / 'ledger.json'))
    book.bind('visitor', 'b-1')
    book.scoped('visitor', 'b-1').claim('conversation', 'visitor')
    task = dict(seat='visitor', binding_id='b-1', conversation_id='conversation', message_id='start')
    def node(id, parent, role, end_turn=False):
        return dict(parent=parent, message=dict(id=id, author=dict(role=role),
                    status='finished_successfully', end_turn=end_turn))
    history = dict(conversation_id='conversation', current_node='final', mapping={
        'user': node('user', None, 'user'),
        'start': node('start', 'user', 'assistant'),
        'tool': node('tool', 'start', 'tool'),
        'final': node('final', 'tool', 'assistant', True),
    })
    return book, task, history


def test_final_descendant_finishes_the_captured_tool_turn(history_case):
    book, task, history = history_case
    assert public_tasks.chat_finished(book, task, history)
    history['mapping']['next'] = dict(parent='final', message=dict(id='next', author=dict(role='user')))
    history['current_node'] = 'next'
    assert public_tasks.chat_finished(book, task, history)


@pytest.mark.parametrize('case', ['other_conversation', 'other_binding', 'other_message',
    'sibling_branch', 'next_turn', 'unfinished', 'tool_terminal', 'cycle', 'duplicate_message'])
def test_unrelated_or_unfinished_nodes_do_not_release(history_case, case):
    book, task, original = history_case
    history = deepcopy(original)
    if case == 'other_conversation': history['conversation_id'] = 'someone-else'
    elif case == 'other_binding': task = {**task, 'binding_id': 'b-2'}
    elif case == 'other_message': task = {**task, 'message_id': 'missing'}
    elif case == 'sibling_branch': history['mapping']['tool']['parent'] = 'user'
    elif case == 'next_turn': history['mapping']['tool']['message']['author']['role'] = 'user'
    elif case == 'unfinished': history['mapping']['final']['message']['status'] = 'in_progress'
    elif case == 'tool_terminal': history['mapping']['final']['message']['author']['role'] = 'tool'
    elif case == 'cycle': history['mapping']['tool']['parent'] = 'final'
    elif case == 'duplicate_message': history['mapping']['copy'] = deepcopy(history['mapping']['start'])
    assert not public_tasks.chat_finished(book, task, history)


async def test_chat_recovery_reads_canonical_parent_graph(monkeypatch):
    paths = []
    async def read(worker, path):
        paths.append(path)
        return {'conversation_id': 'conversation', 'mapping': {}}
    monkeypatch.setattr(public_tasks, '_read_recovery', read)
    await public_tasks.read_chat_history(SimpleNamespace(), 'conversation')
    assert paths == ['conversation/conversation']
    with pytest.raises(ValueError):
        await public_tasks.read_chat_history(SimpleNamespace(), '../other')
    assert len(paths) == 1
