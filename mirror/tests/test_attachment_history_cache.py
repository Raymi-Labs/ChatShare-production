"""Observed completed attachment transcript must survive short history cooldowns."""
import copy
import json
import pytest
from mirror import app
from tests.final_harness import Upstream
from tests.test_conversation_read_cache import BODY, PATH, context


def attachment_body():
    body = copy.deepcopy(BODY)
    body['async_status'] = None
    body['mapping'].update({
        'user': {'message': {'author': {'role': 'user'}, 'status': 'finished_successfully',
            'content': {'content_type': 'text', 'parts': ['read fixture']},
            'metadata': {'attachments': [{'id': 'file_fixture'}]}}},
        'spinner': {'message': {'author': {'role': 'tool', 'name': 'api_tool'}, 'status': 'finished_successfully',
            'content': {'content_type': 'tether_browsing_display'}, 'metadata': {'command': 'spinner', 'status': 'running'}}},
        'context': {'message': {'author': {'role': 'tool', 'name': 'api_tool'}, 'status': 'finished_successfully',
            'content': {'content_type': 'multimodal_text', 'parts': ['fixture']}, 'metadata': {'command': 'context_stuff'}}},
        'recap': {'message': {'author': {'role': 'assistant'}, 'status': 'finished_successfully', 'end_turn': False,
            'content': {'content_type': 'reasoning_recap'}, 'metadata': {'reasoning_status': 'reasoning_ended'}}},
    })
    return body


@pytest.mark.parametrize('schema', ['mapping', 'messages'])
async def test_attachment_transcript_is_cached_and_survives_shared_cooldown(context, schema):
    from mirror import history_cooldown
    from tests.conftest import ACCOUNT
    pool,client,calls,replies,headers=context
    body=attachment_body()
    body['mapping']['system']={'message':{'author':{'role':'system'},'status':'finished_successfully',
        'content':{'content_type':'text','parts':['synthetic system context']},
        'metadata':{'is_visually_hidden_from_conversation':True}}}
    if schema=='messages':
        mapping=body.pop('mapping')
        body['messages']=[dict(v['message'],id=k) for k,v in mapping.items() if k!='answer']+[dict(mapping['answer']['message'],id='answer')]
    replies[PATH]=lambda:Upstream(json.dumps(body).encode())
    try:
        assert (await client.get(PATH,headers=headers)).status_code==200
        history_cooldown.observe((await pool.worker(ACCOUNT)).gate,'60')
        r=await client.get(PATH,headers=headers)
        assert r.status_code==200 and r.json()==body
        assert sum(x[0].endswith(PATH) for x in calls)==1
    finally:await client.aclose();await pool.aclose()


@pytest.mark.parametrize('kind',['async','running','unknown_tool','research','tip','unknown_command'])
def test_incomplete_or_unrecognized_attachment_transcripts_stay_live(kind):
    body=attachment_body()
    if kind=='async':body['async_status']='in_progress'
    if kind=='running':body['mapping']['context']['message']['status']='in_progress'
    if kind=='unknown_tool':body['mapping']['context']['message']['author']['name']='unknown'
    if kind=='research':body['mapping']['context']['message']['author']['name']='research'
    if kind=='tip':body['mapping']['answer']['message']['end_turn']=False
    if kind=='unknown_command':body['mapping']['context']['message']['metadata']['command']='run_unknown_job'
    assert not app._finished_conversation(json.dumps(body).encode())

@pytest.mark.parametrize('role', ['assistant', 'tool'])
def test_hidden_non_system_content_does_not_enter_cache(role):
    body=attachment_body()
    message=body['mapping']['answer' if role=='assistant' else 'context']['message']
    message.setdefault('metadata',{})['is_visually_hidden_from_conversation']=True
    assert not app._finished_conversation(json.dumps(body).encode())

@pytest.mark.parametrize('path', ['conversation/init', 'sentinel/chat-requirements/prepare', 'sentinel/chat-requirements/finalize', '../ces/v1/rgstr', '../ces/statsc/flush', 'amphora/clear_settings_cache'])
async def test_page_initialization_does_not_invalidate_finished_history(context, path):
    pool,client,calls,replies,headers=context
    replies[PATH]=lambda:Upstream(json.dumps(attachment_body()).encode())
    try:
        assert (await client.get(PATH,headers=headers)).status_code==200
        init=await client.post('/backend-api/'+path,json={},headers=headers)
        # Every one of these is a read upstream spells as POST; the mirror
        # forwards it and does not treat it as a history mutation.
        assert init.status_code==200, (path, init.status_code)
        replies[PATH]=lambda:Upstream(b'{}',status=429,headers=[('retry-after','60')])
        assert (await client.get(PATH,headers=headers)).status_code==200
        assert sum(x[0].endswith(PATH) for x in calls)==1
    finally:await client.aclose();await pool.aclose()
