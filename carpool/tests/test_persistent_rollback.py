import importlib.util
import json
from pathlib import Path

import pytest

spec=importlib.util.spec_from_file_location('persistent_rollback',Path(__file__).parents[1]/'deploy/public-slots/persistent_rollback.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
SHA='a'*40
IMAGE='sha256:'+'b'*64

def setup(tmp_path):
    release=tmp_path/'release';release.mkdir()
    (release/'prior-services.json').write_text(json.dumps({'mirror':{'image':IMAGE,'revision':SHA}}))
    (tmp_path/'.env').write_text('SYNTHETIC_PRIVATE=retain\nPUBLIC_MIRROR_REVISION=v3.4.25\nPUBLIC_REVISION=v3.4.24\n')
    return release

def test_persistent_revision_survives_ordinary_compose_recreate(tmp_path):
    release=setup(tmp_path);calls=[]
    def run(args,root):
        calls.append(args)
        if args[:3]==['docker','image','inspect']:return json.dumps([{'Id':IMAGE,'Config':{'Labels':{'org.opencontainers.image.revision':SHA}}}])
        if args[:3]==['docker','image','ls']:return ''
        if 'ps' in args:return 'synthetic-container'
        if args[:2]==['docker','inspect']:return json.dumps([{'Image':IMAGE,'State':{'Running':True}}])
        return ''
    assert m.apply(tmp_path,release,'mirror','v3.4.25',run)['persistent']
    assert m.selected((tmp_path/'.env').read_text(),'PUBLIC_MIRROR_REVISION')==SHA
    assert 'SYNTHETIC_PRIVATE=retain' in (tmp_path/'.env').read_text()
    assert 'PUBLIC_REVISION=v3.4.24' in (tmp_path/'.env').read_text()
    assert not any('rollback-services.json' in str(c) for c in calls)
    # A standard Compose invocation now resolves the persisted SHA, no extra -f.
    m.apply(tmp_path,release,'mirror','v3.4.25',run)
    assert 'v3.4.25' in (release/'rollback-mirror-before.env').read_text()

def test_interrupted_recreation_preserves_target_for_retry(tmp_path):
    release=setup(tmp_path)
    def run(args,root):
        if args[:3]==['docker','image','inspect']:return json.dumps([{'Id':IMAGE,'Config':{'Labels':{'org.opencontainers.image.revision':SHA}}}])
        if 'up' in args:raise RuntimeError('synthetic_failure')
        return ''
    with pytest.raises(RuntimeError):m.apply(tmp_path,release,'mirror','v3.4.25',run)
    assert m.selected((tmp_path/'.env').read_text(),'PUBLIC_MIRROR_REVISION')==SHA
    assert json.loads((release/'rollback-mirror-result.json').read_text())['state']=='incomplete'

def test_revision_race_does_not_touch_env(tmp_path):
    release=setup(tmp_path);before=(tmp_path/'.env').read_text()
    with pytest.raises(ValueError,match='changed'):m.apply(tmp_path,release,'mirror','newer')
    assert (tmp_path/'.env').read_text()==before
