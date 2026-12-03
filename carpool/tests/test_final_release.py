"""Release inventory and partial-switch recovery using files and fake Docker only."""
import copy
import json
from pathlib import Path
import pytest
from tests.test_review3_release import generated, release, artifacts, docker_stub


@pytest.mark.parametrize('defect', ['missing', 'hash', 'version', 'protocol', 'unit', 'placeholder', 'source'])
def test_host_preflight_fails_before_container_action(generated, monkeypatch, defect):
    doc, path = generated
    item = doc['host_inventory']['runtime']
    if defect == 'missing': item['path'] = str(Path(item['path'])/'missing')
    elif defect == 'hash': item['sha256'] = '1'*64
    elif defect == 'version': item['version'] = 'wrong-version'
    elif defect == 'placeholder': item['sha256'] = '0'*64
    elif defect == 'source': doc['host_inventory']['chrome']['source_sha256']='1'*64
    else:
        entry=doc['host_inventory']['config_protocol']; p=Path(entry['path'])
        config=json.loads(p.read_text())
        if defect == 'protocol': config['compatible_schema']=18
        else: config['units']['runtime']['sha256']='1'*64
        p.write_text(json.dumps(config));entry['sha256']=release._path_sha256(p)
    monkeypatch.setattr(release,'docker',lambda *a:pytest.fail('Docker must not run'))
    with pytest.raises(ValueError): release.preflight(doc)


def test_complete_inventory_passes_and_schema18_not_rollback(generated,monkeypatch):
    doc,_=generated
    assert set(release.verify_host_inventory(doc['host_inventory']))==release.HOST_ITEMS
    release.validate_manifest(doc,'staging',doc['target']['hostname'])
    doc['compatible_schema']=18
    with pytest.raises(ValueError,match='schema-19'):release.validate_manifest(doc,'staging',doc['target']['hostname'])


def test_partial_switch_restores_compatible_set_only_when_selected(generated, monkeypatch, tmp_path):
    doc,path=generated
    monkeypatch.setattr(release.socket,'gethostname',lambda:doc['target']['hostname'])
    original=docker_stub(doc,[])
    running={name:'old-'+name for name in release.SERVICES}
    mutations=[]
    def docker(*args):
        response=json.loads(original(*args)) if args[0]=='inspect' else None
        if response:
            name=next(n for n,s in doc['services'].items() if s['container']==args[1])
            response[0]['Image']=running[name]
            return json.dumps(response)
        return original(*args)
    def run(args,**kw):
        mutations.append(args[-1])
        if len(mutations)==2: raise RuntimeError('synthetic partial switch')
        running[args[-1]]='sha256:'+args[-1]
    monkeypatch.setattr(release,'docker',docker)
    monkeypatch.setattr(release,'run',run)
    folder=tmp_path/'failure';folder.mkdir()
    monkeypatch.setattr(release.tempfile,'mkdtemp',lambda **kw:str(folder))
    with pytest.raises(RuntimeError,match='incomplete'): release.rollback(path,'staging',True,recover=True)
    result=json.loads((folder/'failure-state.json').read_text())
    assert result['services']['carpool']['image']=='sha256:carpool'
    assert result['services']['mirror']['image']=='old-mirror'
    assert result['compatible_set_restored'] is True
    assert running=={n:'sha256:'+n for n in release.SERVICES}
    assert mutations==['carpool','mirror','carpool','mirror','worker']


def test_inventory_placeholder_cannot_pass_example_preflight():
    target=json.loads((Path(__file__).parents[1]/'deploy/release-target.example.json').read_text())
    with pytest.raises(ValueError):release.validate_host_inventory(target['host_inventory'])
