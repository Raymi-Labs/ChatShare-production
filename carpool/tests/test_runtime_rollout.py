"""No server access or real mutation; exercise rollout failure fences."""
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest


@pytest.fixture
def rollout(tmp_path,monkeypatch):
    path=Path(__file__).parents[1]/'deploy/public-slots/runtime_v3_4_9.py'
    spec=importlib.util.spec_from_file_location('runtime_rollout',path)
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    monkeypatch.setattr(m,'PROD',tmp_path)
    return m


def test_idle_database_rejects_running_or_queued_and_does_not_write(rollout,tmp_path):
    p=tmp_path/'site-state';p.mkdir()
    db=sqlite3.connect(p/'public.sqlite3')
    for table in ('chrome_imports','public_slot_operations','jobs','slot_jobs'):
        db.execute('CREATE TABLE '+table+'(state TEXT)')
    db.commit();rollout.idle_database()
    for table in ('chrome_imports','public_slot_operations','jobs','slot_jobs'):
        db.execute('INSERT INTO '+table+" VALUES ('running')");db.commit()
        with pytest.raises(RuntimeError,match='active_import_or_job'):rollout.idle_database()
        assert db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]==1
        db.execute('DELETE FROM '+table);db.commit()


def test_controller_update_preserves_unrelated_private_config(rollout,tmp_path,monkeypatch):
    config=tmp_path/'config.json';config.write_text(json.dumps({'api_key':'synthetic','runtime_dir':'old','python':'old-python','template':{'port':91}}));config.chmod(0o600)
    monkeypatch.setattr(rollout,'CONFIG',config)
    rollout.controller_update({'runtime_dir':'new','python':'new-python'})
    assert json.loads(config.read_text())=={'api_key':'synthetic','runtime_dir':'new','python':'new-python','template':{'port':91}}
    assert config.stat().st_mode&0o777==0o600


def test_rollback_preview_never_stops_services(rollout,tmp_path,monkeypatch):
    p=tmp_path/'releases/v3.4.9/runtime-rollout';p.mkdir(parents=True)
    (p/'manifest.json').write_text(json.dumps({'tag':'v3.4.9','states':{rollout.unit_for(s):{} for s in rollout.SLOTS}}))
    monkeypatch.setattr(rollout,'command',lambda *a:pytest.fail('preview must not run commands'))
    assert rollout.rollback('v3.4.9')['runtime_count']==9


def test_rollback_failure_restores_worker_and_controller(rollout,tmp_path,monkeypatch):
    p=tmp_path/'releases/v3.4.9/runtime-rollout';p.mkdir(parents=True)
    (p/'manifest.json').write_text(json.dumps({'tag':'v3.4.9','states':{rollout.unit_for(s):{} for s in rollout.SLOTS},'drops':{rollout.unit_for(s):None for s in rollout.SLOTS}}))
    calls=[]
    monkeypatch.setattr(rollout,'command',lambda *a:calls.append(a) or '')
    monkeypatch.setattr(rollout,'worker_state',lambda:True)
    monkeypatch.setattr(rollout,'idle_database',lambda:None)
    monkeypatch.setattr(rollout,'health',lambda *a,**kw:True)
    monkeypatch.setattr(rollout,'props',lambda *a:{'ActiveState':'active'})
    def fail(*a):raise RuntimeError('synthetic_failure')
    monkeypatch.setattr(rollout,'restore_drop',fail)
    with pytest.raises(RuntimeError,match='synthetic_failure'):rollout.rollback('v3.4.9',True)
    assert ('docker','stop','--time','60',rollout.WORKER) in calls
    assert calls[-2:]==[('systemctl','start',rollout.CONTROLLER),('docker','start',rollout.WORKER)]
