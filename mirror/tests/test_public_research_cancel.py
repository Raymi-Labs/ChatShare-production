"""Only an observed, exact user_stopped research invocation is cancellable."""
import copy
import json

import pytest

from mirror import public_tasks
from tests.test_final_research import FIXTURE, bound, learn


def stopped():
    history = copy.deepcopy(FIXTURE['completed_history'])
    for message in history['messages']:
        sdk = message.get('metadata', {}).get('chatgpt_sdk')
        if sdk:
            sdk['widget_state'] = json.dumps({'status':'user_stopped',
                'research_stopped_at':'2026-10-19T20:10:38.255712Z'})
    return history


@pytest.mark.parametrize('defect', [None, 'other_tool', 'other_binding', 'other_parent',
                                   'other_session', 'running', 'missing_stop', 'unknown_status'])
def test_research_cancel_requires_exact_owned_trusted_stopped_state(tmp_path, defect):
    book, a, _ = bound(tmp_path)
    learn(a)
    relation = a.research_relations('A')[0]
    task = dict(seat='A', binding_id='b-1', conversation_id=relation['conversation'], tool_id=relation['tool'])
    history = stopped()
    if defect == 'other_tool': task['tool_id'] = 'other'
    elif defect == 'other_binding': task['binding_id'] = 'other'
    elif defect == 'other_parent': history['conversation_id'] = 'other'
    for message in history['messages']:
        sdk = message.get('metadata', {}).get('chatgpt_sdk')
        if not sdk: continue
        if defect == 'other_session': sdk['tool_response_metadata']['async_task_conversation_id'] = 'other'
        state = json.loads(sdk['widget_state'])
        if defect == 'running': state['status'] = 'in_progress'
        if defect == 'unknown_status': state['status'] = 'maybe_stopped'
        if defect == 'missing_stop': state.pop('research_stopped_at')
        sdk['widget_state'] = json.dumps(state)
    assert public_tasks.research_cancelled(book, task, history) is (defect is None)


async def test_admin_stop_uses_exact_owned_research_session(tmp_path):
    from types import SimpleNamespace
    book,a,_=bound(tmp_path);learn(a)
    relation=a.research_relations('A')[0]
    task=dict(seat='A',binding_id='b-1',kind='research',conversation_id=relation['conversation'],tool_id=relation['tool'])
    calls=[]
    class Response:
        async def stream(self):
            yield b'{}'
        async def close(self):pass
    class Gate:
        settings=SimpleNamespace(upstream_origin='https://upstream.test')
        async def access_token(self):return ''
        def outbound_headers(self,*a,**k):return {}
        async def open(self,**kwargs):calls.append(kwargs);return Response()
    await public_tasks.stop_known_task(SimpleNamespace(gate=Gate()),book,task)
    body=json.loads(calls[0]['body'])
    assert body['params']=={'name':'stop','arguments':{'session_id':relation['session']}}
    assert body['conversation_id']==relation['conversation']
    assert body['message_id']==relation['tool']
    task['tool_id']='other-tool'
    await public_tasks.stop_known_task(SimpleNamespace(gate=Gate()),book,task)
    assert len(calls)==1
