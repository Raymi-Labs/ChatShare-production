"""Generated release artifacts and pre-mutation target validation; no Docker daemon."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[2]


def load(name,file):
    spec=importlib.util.spec_from_file_location(name,ROOT/'carpool/deploy'/file)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


release=load('review3_release','release_set.py')
artifacts=load('review3_artifacts','release_artifacts.py')


@pytest.fixture
def generated(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT/'carpool/deploy'))
    target=json.loads((ROOT/'carpool/deploy/release-target.example.json').read_text())
    from tests.release_fixture import host_inventory
    target['host_inventory']=host_inventory(tmp_path,release)
    monkeypatch.setattr(release,'installed_chrome_version',lambda:'150.0.1.2-1')
    metadata=tmp_path/'metadata';metadata.mkdir()
    for i,name in enumerate(artifacts.SERVICES):
        (metadata/(name+'.json')).write_text(json.dumps({'containerimage.digest':'sha256:'+str(i+1)*64}))
    doc=artifacts.generate(target,metadata,tmp_path/'release')
    return doc, tmp_path/'release/release.json'


def docker_stub(doc, calls, mismatch=None):
    config=json.loads(Path(doc['services']['carpool']['compose_file']).read_text())
    if mismatch=='environment': config['services']['carpool']['environment']['CARPOOL_ENVIRONMENT_ID']='production'
    if mismatch=='mount': config['services']['carpool']['volumes'][0]['source']='/production/state'
    if mismatch=='container': config['services']['carpool']['container_name']='production-carpool'
    if mismatch=='origin': config['services']['mirror']['environment']['MIRROR_PUBLIC_ORIGIN']='https://production.test'
    def docker(*args):
        calls.append(args)
        if args[0]=='exec':
            if args[-1]=='carpool.e2e_identity': return json.dumps({k:doc['target'][k] for k in ('environment_id','base','chat','db_path')})
            return '19'
        if args[0]=='image':
            name=next(n for n,s in doc['services'].items() if s['image']==args[-1])
            # Read required metadata from the actual Dockerfile, not a fabricated compatibility label set.
            path=ROOT/({'carpool':'carpool/Dockerfile','mirror':'mirror-mvp/Dockerfile','worker':'carpool/deploy/chatshare-slot-worker/Dockerfile'}[name])
            import re
            labels=dict(re.findall(r'(chatshare\.[a-z_]+)="([^"]+)"',path.read_text()))
            if mismatch == 'service': labels['chatshare.service'] = 'wrong-service'
            return json.dumps([{'Id':'sha256:'+name,'RepoDigests':[args[-1]],'Config':{'Labels':labels}}])
        if args[0]=='compose': return json.dumps(config)
        if args[0]=='inspect':
            name=next(n for n,s in doc['services'].items() if s['container']==args[1])
            return json.dumps([{'Image':'sha256:'+name,'State':{'Running':True},'Config':{'Labels':{
                'com.docker.compose.project':doc['services'][name]['compose_project'],
                'com.docker.compose.service':name}}}])
        raise AssertionError(args[0])
    return docker


@pytest.mark.parametrize('mismatch',['environment','mount','container','origin','service'])
def test_compose_mismatch_refused_before_first_up(generated,monkeypatch,mismatch):
    doc,path=generated;calls=[];mutations=[]
    monkeypatch.setattr(release.socket,'gethostname',lambda:doc['target']['hostname'])
    monkeypatch.setattr(release,'docker',docker_stub(doc,calls,mismatch))
    monkeypatch.setattr(release,'run',lambda args,**kw:mutations.append(args))
    with pytest.raises(ValueError): release.rollback(path,'staging',True)
    assert mutations==[]
    assert all('up' not in call for call in calls)


def test_generated_manifest_and_real_dockerfile_metadata_preflight(generated,monkeypatch):
    doc,path=generated;calls=[]
    monkeypatch.setattr(release.socket,'gethostname',lambda:doc['target']['hostname'])
    monkeypatch.setattr(release,'docker',docker_stub(doc,calls))
    assert release.rollback(path,'staging')=='validated; no changes'
    assert any('--no-env-resolution' in call for call in calls)
    assert {name for name in doc['services']}=={'carpool','mirror','worker'}
    compose=json.loads(Path(doc['services']['worker']['compose_file']).read_text())
    assert 'network_mode' not in compose['services']['worker']
    assert compose['networks']['default']['driver'] == 'bridge'
    assert 'code' not in json.dumps(compose['services']['worker']['volumes'])


@pytest.mark.parametrize('bad',['relative','duplicate'])
def test_manifest_rejects_ambiguous_write_targets(generated,bad):
    doc,_=generated
    if bad=='relative':doc['services']['worker']['compose_file']='compose.json'
    else:doc['services']['worker']['compose_service']='carpool'
    with pytest.raises(ValueError): release.validate_manifest(doc,'staging',doc['target']['hostname'])


def test_partial_apply_reports_each_actual_version(generated,monkeypatch,tmp_path,capsys):
    doc,path=generated;calls=[];mutations=[]
    monkeypatch.setattr(release.socket,'gethostname',lambda:doc['target']['hostname'])
    monkeypatch.setattr(release,'docker',docker_stub(doc,calls))
    def run(args,**kwargs):
        mutations.append(args)
        if len(mutations)==2: raise RuntimeError('compose failure')
    monkeypatch.setattr(release,'run',run)
    failure_dir=tmp_path/'failure';failure_dir.mkdir()
    monkeypatch.setattr(release.tempfile,'mkdtemp',lambda **kw:str(failure_dir))
    with pytest.raises(RuntimeError,match='incomplete'): release.rollback(path,'staging',True,recover=True)
    state=json.loads((failure_dir/'failure-state.json').read_text())
    assert set(state['services'])==release.SERVICES
    assert all('--no-deps' in cmd for cmd in mutations)
    assert state['compatible_set_restored'] is True
    assert state['compatible_schema']==19
    assert 'rollback verified' not in capsys.readouterr().out


@pytest.mark.parametrize('plan', ['free', 'plus', 'pro'])
@pytest.mark.parametrize('body,expected', [
    ('data: {"message":{"author":{"role":"assistant"},"content":{"parts":["pong"]}}}\n\ndata: [DONE]\n\n',True),
    ('data: [DONE]\n\n',False),
    ('data: {"message":{"author":{"role":"assistant"},"content":{"parts":["pong [DONE]"]}}}\n\n',False),
    ('data: {"error":"failed"}\n\ndata: [DONE]\n\n',False),
    ('data: {"message":{"author":{"role":"assistant"},"content":{"parts":["pong"]}}}\n\ndata: {"type":"message_stream_complete"}\n\n',True),
    ('data: {"message":{"author":{"role":"assistant"},"content":{"parts":["pong"]}}}\n\ndata: {"type":"error"}\n\ndata: [DONE]\n\n',False),
], ids=['assistant-done', 'done-only', 'fake-done', 'stream-error', 'complete-event', 'error-after-content'])
async def test_executable_protocol_probe_requires_complete_send(generated,monkeypatch,body,expected,plan):
    import sys
    sys.path.insert(0,str(ROOT/'mirror-mvp'))
    import httpx
    from curl_cffi.requests import AsyncSession
    from mirror.accounts import Account, StaticAccounts
    from mirror.app import SEND_PATH, create_app
    from mirror.config import Settings
    from mirror.pool import Pool
    from mirror.upstream import Gate

    from mirror import seats
    probe=load('review3_probe','release_probe.py')
    doc,_=generated;target=doc['target'];key='synthetic-fixture-key'
    monkeypatch.setenv('CARPOOL_ENVIRONMENT_ID',target['environment_id'])
    fixture={k:target[k] for k in ('environment_id','base','chat')}
    fixture.update(sessions=['session-a','session-b'],send_request={'body':{'action':'next'}})
    pool = Pool(Settings(upstream_origin='http://127.0.0.1:1', proxy=None, cookies={},
                         user_agent='test', originator='', carpool_key=key),
                StaticAccounts([Account('fixture-account', plan=plan)]))
    # Observe the HTTP body like an external probe; incomplete streams now
    # raise server-side, and must still fail the unchanged send proof below.
    mirror_transport = httpx.ASGITransport(app=create_app(pool), raise_app_exceptions=False)
    upstream_paths = []
    opened = []
    real_open = Gate.open

    async def counted_open(self, **kwargs):
        opened.append(kwargs['url'])
        return await real_open(self, **kwargs)

    class Reply(httpx.Response):
        async def aiter_content(self):
            async for chunk in self.aiter_bytes():
                yield chunk

        async def acontent(self):
            return self.content

    async def upstream(self, method, url, **kwargs):
        path = httpx.URL(url).path
        upstream_paths.append(path)
        if path == '/api/auth/session':
            return Reply(200, json={'accessToken': 'synthetic-upstream'})
        assert (method, path) == ('POST', '/' + SEND_PATH)
        return Reply(200, headers={'content-type': 'text/event-stream'}, text=body)

    # Keep Gate, Pool, wall, binding authorization and forwarding real.
    monkeypatch.setattr(AsyncSession, 'request', upstream)
    monkeypatch.setattr(Gate, 'open', counted_open)
    issued=[]
    issued_passes=[]
    async def network(request):
        if request.url.path=='/chat/enter':
            issued.append(len(issued)+1)
            return httpx.Response(303,headers={'Location':target['chat']+'/enter?t='+str(issued[-1])})
        if request.url.path=='/enter':
            n=issued[-1]
            cookie,_=seats.issue_pass(seats.pass_key(key),'fixture-account','seat-'+str(n),9999999999,binding_id='b-'+str(n),grant_id='g'+str(n))
            pool.ledger('fixture-account').bind('seat-'+str(n), 'b-'+str(n))
            issued_passes.append(cookie)
            return httpx.Response(303,headers={'Location':'/','Set-Cookie':seats.COOKIE+'='+cookie+'; Path=/'})
        if request.url.path=='/internal/entry/validate':
            payload=json.loads(request.content);valid=payload['grant_id']=='g'+payload['binding_id'].split('-')[1]
            return httpx.Response(200 if valid else 403,json={'valid':valid})
        if request.url.path.startswith('/backend-api/'):
            return await mirror_transport.handle_async_request(request)
        raise AssertionError(request.url.path)
    try:
        if expected:
            result=await probe.probe(doc,fixture,key,transport=httpx.MockTransport(network))
            assert all(result[k] for k in release.PROOFS)
        else:
            with pytest.raises(ValueError, match='^send incomplete$'):
                await probe.probe(doc,fixture,key,transport=httpx.MockTransport(network))
        assert upstream_paths.count('/' + SEND_PATH) == 1
        assert len(opened) == 1
        async with httpx.AsyncClient(transport=mirror_transport, base_url=target['chat']) as client:
            refused = await client.post('/backend-api/conversation', json=fixture['send_request']['body'],
                                        headers={'Cookie': seats.COOKIE + '=' + issued_passes[0]})
        assert refused.status_code == 403
        assert len(opened) == 1, 'the old URL must not reach Gate.open'
    finally:
        await pool.aclose()
