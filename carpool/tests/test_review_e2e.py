import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

spec=importlib.util.spec_from_file_location('review_e2e',Path(__file__).parents[1]/'tools/run_e2e.py')
e2e=importlib.util.module_from_spec(spec)
spec.loader.exec_module(e2e)


def descriptor(tmp_path):
    data=dict(environment_id='staging',base='https://staging.test',chat='https://chat.staging.test',ssh_host='tester@staging',container='carpool-test',db_path='/data/staging.db')
    path=tmp_path/'environment.json'
    path.write_text(json.dumps(data))
    return path,data


def test_e2e_url_mismatch_fails_before_ssh(tmp_path,monkeypatch):
    path,data=descriptor(tmp_path)
    monkeypatch.setattr(e2e,'ssh',lambda *a,**k:pytest.fail('SSH on mismatched environment'))
    with pytest.raises(ValueError): e2e.bind_environment(str(path),'https://other.test',data['chat'])


def test_e2e_remote_identity_mismatch_blocks_writes(tmp_path,monkeypatch):
    path,data=descriptor(tmp_path)
    observed={k:data[k] for k in ('environment_id','base','chat','db_path')}
    observed['environment_id']='production'
    calls=[]
    def ssh(cmd,**kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0,stdout=json.dumps(observed))
    monkeypatch.setattr(e2e,'ssh',ssh)
    with pytest.raises(ValueError): e2e.bind_environment(str(path),data['base'],data['chat'])
    with pytest.raises(RuntimeError): e2e.docker('write')
    assert len(calls)==1 and calls[0].endswith('carpool.e2e_identity')


def test_e2e_verified_staging_writes_only_staging(tmp_path,monkeypatch):
    path,data=descriptor(tmp_path)
    calls=[]
    def ssh(cmd,**kw):
        calls.append((cmd,kw.get('host') or e2e.SSH_HOST))
        return SimpleNamespace(returncode=0,stdout=json.dumps({k:data[k] for k in ('environment_id','base','chat','db_path')}))
    monkeypatch.setattr(e2e,'ssh',ssh)
    e2e.bind_environment(str(path),data['base'],data['chat'])
    e2e.docker('synthetic-command')
    assert all(host=='tester@staging' for cmd,host in calls)
    assert 'carpool-test synthetic-command' in calls[-1][0]


@pytest.mark.parametrize('existing',[[],['chat2']])
def test_e2e_missing_material_never_reports_success(tmp_path,monkeypatch,existing):
    for name in existing: (tmp_path/(name+'.sid')).write_text('synthetic')
    monkeypatch.setattr(e2e,'RUNS',tmp_path/'runs')
    monkeypatch.setattr(e2e,'run_with_retries',lambda *a:pytest.fail('incomplete run executed'))
    with pytest.raises(SystemExit) as error:
        e2e.main(['--base','https://test','--chat','https://chat.test','--sid-dir',str(tmp_path),'--scenario','site,chat'])
    assert error.value.code!=0


@pytest.mark.parametrize('scenario',['site','chat','order'])
@pytest.mark.parametrize('invalid',['missing','wrong','production','absent'])
def test_complete_sid_directory_never_bypasses_environment(tmp_path,monkeypatch,scenario,invalid):
    path,data=descriptor(tmp_path)
    for seat in ('chat1','chat2','chat3'): (tmp_path/(seat+'.sid')).write_text('synthetic')
    if invalid=='production': data['environment_id']='production'; path.write_text(json.dumps(data))
    if invalid=='wrong': data['base']='https://other.test'; path.write_text(json.dumps(data))
    if invalid=='missing': path=tmp_path/'absent.json'
    monkeypatch.setattr(e2e,'run_with_retries',lambda *a:pytest.fail('journey reached'))
    monkeypatch.setattr(e2e,'ssh',lambda *a,**k:pytest.fail('unverified environment reached SSH'))
    args=['--scenario',scenario,'--sid-dir',str(tmp_path),'--base','https://staging.test','--chat',data['chat']]
    if invalid!='absent': args+=['--environment',str(path)]
    with pytest.raises(SystemExit): e2e.main(args)
