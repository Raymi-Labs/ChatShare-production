import importlib.util
import sqlite3
import subprocess
from pathlib import Path

import pytest

spec=importlib.util.spec_from_file_location('offsite_backup',Path(__file__).parents[1]/'deploy/maintenance/offsite_backup.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

@pytest.fixture
def recipient(tmp_path):
    key,cert=tmp_path/'private.key',tmp_path/'public.pem'
    subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-subj','/CN=synthetic-test',
                    '-keyout',str(key),'-out',str(cert),'-days','1'],check=True,capture_output=True)
    return key,cert

def test_encrypted_snapshot_restores_live_wal_and_private_files(tmp_path,recipient):
    live=tmp_path/'source.db'
    c=sqlite3.connect(live);c.execute('PRAGMA journal_mode=WAL');c.execute('CREATE TABLE accounts(id TEXT)')
    c.execute("INSERT INTO accounts VALUES ('synthetic')");c.commit()
    secret=tmp_path/'config';secret.write_text('synthetic-private-value')
    config={'sources':[{'source':str(live),'target':'site-state/public.sqlite3'}, {'source':str(secret),'target':'config/env'}]}
    result=m.create(config,tmp_path/'snapshots',recipient[1])
    cipher=tmp_path/'snapshots'/result['file']
    assert b'synthetic-private-value' not in cipher.read_bytes()
    report=m.restore(cipher,recipient[0],tmp_path/'restored')
    assert report['sqlite_read_write_verified']==1
    assert (tmp_path/'restored/config/env').read_text()=='synthetic-private-value'
    with sqlite3.connect(tmp_path/'restored/site-state/public.sqlite3') as db:
        assert db.execute('SELECT id FROM accounts').fetchone()[0]=='synthetic'
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='__offsite_restore_probe'").fetchone()
    with pytest.raises(ValueError,match='target_must_not_exist'):m.restore(cipher,recipient[0],tmp_path/'restored')
    c.close()

def test_ciphertext_tampering_never_promotes_restore(tmp_path,recipient):
    f=tmp_path/'source';f.write_text('synthetic')
    result=m.create({'sources':[{'source':str(f),'target':'file'}]},tmp_path/'snapshots',recipient[1])
    cipher=tmp_path/'snapshots'/result['file'];data=bytearray(cipher.read_bytes());data[-1]^=1;cipher.write_bytes(data)
    with pytest.raises(RuntimeError):m.restore(cipher,recipient[0],tmp_path/'rejected')
    assert not (tmp_path/'rejected').exists()
    assert not list(tmp_path.glob('.decrypt-*'))

def test_missing_and_symlink_sources_fail_closed(tmp_path,recipient):
    f=tmp_path/'missing'
    with pytest.raises(RuntimeError):m.create({'sources':[{'source':str(f),'target':'file'}]},tmp_path/'snapshots',recipient[1])
    target=tmp_path/'target';target.write_text('synthetic');f.symlink_to(target)
    with pytest.raises(ValueError):m.create({'sources':[{'source':str(f),'target':'file'}]},tmp_path/'snapshots',recipient[1])


def test_repeat_pull_rechecks_source_age_and_stored_integrity(tmp_path, monkeypatch):
    import datetime
    import hashlib
    dest=tmp_path/'offsite';dest.mkdir()
    payload=b'synthetic-encrypted-data'
    sha=hashlib.sha256(payload).hexdigest()
    saved=dest/f'chatshare-{sha}.cms';saved.write_bytes(payload)
    config=dict(destination=str(dest),ssh_key='synthetic',known_hosts='synthetic',source='synthetic',private_key='synthetic')
    def download(*args, **kwargs):
        kwargs['stdout'].write(payload)
        return subprocess.CompletedProcess(args,0)
    monkeypatch.setattr(m.subprocess,'run',download)
    age=37
    def verified(*args):
        return {'snapshot_created_utc':(datetime.datetime.now(datetime.UTC)-datetime.timedelta(hours=age)).isoformat()}
    monkeypatch.setattr(m,'restore',verified)
    with pytest.raises(RuntimeError,match='stale_source'):m.pull(config)
    age=1
    assert m.pull(config)['result']=='already_verified'
    saved.write_bytes(b'corrupt')
    with pytest.raises(RuntimeError,match='stored_snapshot_corrupt'):m.pull(config)
