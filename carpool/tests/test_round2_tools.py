import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_chat_turn_proof import verify
from tests.test_e2e_tools import fastlib
from tests.test_review_e2e import descriptor, e2e

spec=importlib.util.spec_from_file_location('release_set',Path(__file__).parents[1]/'deploy/release_set.py')
release=importlib.util.module_from_spec(spec);spec.loader.exec_module(release)


@pytest.mark.parametrize('answer',[SimpleNamespace(returncode=0,stdout='0'),SimpleNamespace(returncode=1,stdout=''),subprocess.TimeoutExpired('ssh',30)])
def test_cleanup_failure_never_passes(tmp_path,monkeypatch,answer):
    _,data=descriptor(tmp_path); monkeypatch.setattr(e2e,'ENVIRONMENT',data)
    def ssh(cmd,**kw):
        assert kw['host']==data['ssh_host'] and data['container'] in cmd and data['db_path'] in cmd
        assert '/state/carpool.db' not in cmd
        if isinstance(answer,BaseException): raise answer
        return answer
    monkeypatch.setattr(e2e,'ssh',ssh)
    assert not e2e.cleanup_result({'scenario':'order','ok':True,'order_id':'o-test'})['ok']


def test_sid_dir_does_not_bypass_order_environment(tmp_path,monkeypatch):
    (tmp_path/'chat3.sid').write_text('synthetic')
    monkeypatch.setattr(e2e,'run_with_retries',lambda *a:pytest.fail('unverified write'))
    with pytest.raises(SystemExit):
        e2e.main(['--base','https://test','--chat','https://chat.test','--scenario','order','--sid-dir',str(tmp_path)])


@pytest.mark.parametrize('body,stop,error,done',[
    ('data: {"text":"pong [DONE] message_stream_complete"}\n\n',False,False,False),
    ('data: [DONE]\n\n',True,False,False),
    ('data: [DONE]\n\ndata: {"error":"bad"}\n\n',False,True,False),
    ('data: {"type":"message_stream_complete"}\n\n',False,False,True),
])
def test_turn_requires_semantic_event_and_finished_ui(body,stop,error,done):
    proof=verify.NetworkProof(None,None);proof.sent={'this-turn':{'status':200}}
    proof.stream_chunk('this-turn',body)
    state={'reply':'pong','stop':stop}
    if error:
        with pytest.raises(RuntimeError):fastlib.turn_complete(proof,state)
    else: assert bool(fastlib.turn_complete(proof,state))==done


def manifest(tmp_path):
    probe=tmp_path/'probe';probe.write_text('fixture')
    return {'schema_version':1,'target':{'environment_id':'test','hostname':'host'},
        'protocol':{'binding':2,'slot_jobs':2},
        'services':{n:{'image':'registry/'+n+'@sha256:'+'a'*64,'container':n,
            'compose_dir':'/opt/'+n,'compose_file':'/opt/'+n+'/compose.yml','compose_service':n}
            for n in ('carpool','mirror','worker')},
        'probe':{'program':str(probe),'sha256':hashlib.sha256(probe.read_bytes()).hexdigest()}}


@pytest.mark.parametrize('bad',['single','protocol','mutable','host'])
def test_incompatible_release_refused_before_docker(tmp_path,monkeypatch,bad):
    doc=manifest(tmp_path)
    if bad=='single':doc['services'].pop('mirror')
    if bad=='protocol':doc['protocol']['binding']=1
    if bad=='mutable':doc['services']['worker']['image']='worker:latest'
    if bad=='host':doc['target']['hostname']='wrong'
    monkeypatch.setattr(release,'docker',lambda *a:pytest.fail('mutation before validation'))
    with pytest.raises(ValueError):release.validate_manifest(doc,'test','host')


@pytest.mark.parametrize('mismatch',['protocol_probe','running_digest'])
def test_dashboard_redirect_cannot_prove_rollback(tmp_path,monkeypatch,mismatch):
    doc=manifest(tmp_path); ids={n:'sha256:'+n for n in doc['services']}
    def docker(*args):return json.dumps([{'Image':ids[args[1]] if mismatch!='running_digest' else 'wrong','State':{'Running':True}}])
    monkeypatch.setattr(release,'docker',docker)
    monkeypatch.setattr(release,'run',lambda *a,**k:json.dumps({'dashboard':303}))
    with pytest.raises(RuntimeError):release.verify(doc,ids,tmp_path/'release.json')


def test_release_preflight_rejects_schema_before_any_mutation(tmp_path,monkeypatch):
    doc=manifest(tmp_path)
    doc['target'].update(base='https://site.test',chat='https://chat.test',db_path='/data/test.db')
    calls=[]
    def docker(*args):
        calls.append(args)
        if args[0]=='exec' and args[-1]=='carpool.e2e_identity':
            return json.dumps({k:doc['target'][k] for k in ('environment_id','base','chat','db_path')})
        if args[0]=='exec':return '16'
        return json.dumps([{'Id':'sha256:fake','RepoDigests':[args[-1]],'Config':{'Labels':{
            'chatshare.binding_protocol':'2','chatshare.slot_jobs_protocol':'2',
            'chatshare.schema_min':'14','chatshare.schema_max':'15'}}}])
    monkeypatch.setattr(release,'docker',docker)
    with pytest.raises(ValueError):release.preflight(doc)
    assert all(c[0] in ('exec','image') for c in calls)


def test_release_set_verifies_all_three_digests_and_protocols(tmp_path,monkeypatch):
    doc=manifest(tmp_path); ids={n:'sha256:'+n for n in doc['services']}
    calls=[]
    def docker(*args):
        calls.append(args)
        return json.dumps([{'Image':ids[args[1]],'State':{'Running':True}}])
    monkeypatch.setattr(release,'docker',docker)
    proof={'environment_id':'test','images':ids,**dict.fromkeys(release.PROOFS,True)}
    monkeypatch.setattr(release,'run',lambda *a,**k:json.dumps(proof))
    release.verify(doc,ids,tmp_path/'release.json')
    assert {c[1] for c in calls}==release.SERVICES
