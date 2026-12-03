import importlib.util
from pathlib import Path

import pytest
from carpool.db import Db

spec=importlib.util.spec_from_file_location('daily_backup',Path(__file__).parents[1]/'deploy/maintenance/daily_backup.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def test_missing_source_does_not_create_empty_database(tmp_path):
    with pytest.raises(RuntimeError,match='missing'):m.run(tmp_path/'missing',tmp_path/'snapshots')
    assert not (tmp_path/'missing').exists()

def test_real_restore_and_retention_only_after_success(tmp_path,monkeypatch):
    source=tmp_path/'source.db';db=Db(source);db.migrate();db.close()
    dest=tmp_path/'snapshots'
    for stamp in ['20260101-000000','20260102-000000']:
        monkeypatch.setattr(m.backup,'_stamp',lambda:stamp)
        m.run(source,dest,keep=1)
    assert len(list(dest.glob('*.db')))==1
    monkeypatch.setattr(m.backup,'_stamp',lambda:'20260103-000000')
    monkeypatch.setattr(m.backup,'drill',lambda *a:(False,'bad'))
    with pytest.raises(RuntimeError,match='drill_failed'):m.run(source,dest,keep=1)
    assert (dest/'carpool-20260102-000000.db').exists()
    assert len(list(dest.glob('*.verified.json')))==1
