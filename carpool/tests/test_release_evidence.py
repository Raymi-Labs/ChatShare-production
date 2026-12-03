import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

spec=importlib.util.spec_from_file_location('release_evidence',Path(__file__).parents[1]/'deploy/release_evidence.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
SHA='a'*40


def fixture():
    run=dict(head_sha=SHA,status='completed',conclusion='success',path=m.WORKFLOW,repository={'full_name':m.REPO},id=123,run_attempt=1,html_url='https://synthetic')
    jobs=[dict(name='test-'+name,conclusion='success',steps=[dict(name=step,conclusion='success') for step in ['Full component suite','Retain JUnit evidence in logs']]) for name in ['carpool','mirror-mvp']]
    return run,jobs


def test_only_actual_full_suite_jobs_for_exact_source_qualify():
    run,jobs=fixture()
    assert m.validate(run,jobs,SHA)['sha']==SHA
    for field,value in [('head_sha','b'*40),('conclusion','failure'),('path','cleanup.yml')]:
        with pytest.raises(ValueError):m.validate({**run,field:value},jobs,SHA)
    with pytest.raises(ValueError):m.validate(run,jobs[:1],SHA)
    jobs[0]['steps'][0]['conclusion']='skipped'
    with pytest.raises(ValueError):m.validate(run,jobs,SHA)


def test_signed_receipt_rejects_tampering_wrong_sha_and_missing_files(tmp_path):
    key=tmp_path/'key';pub=tmp_path/'pub'
    subprocess.run(['openssl','genpkey','-algorithm','RSA','-pkeyopt','rsa_keygen_bits:2048','-out',str(key)],check=True,capture_output=True)
    subprocess.run(['openssl','pkey','-in',str(key),'-pubout','-out',str(pub)],check=True,capture_output=True)
    payload=tmp_path/'tests.json';payload.write_text(json.dumps(m.validate(*fixture(),SHA)))
    subprocess.run(['openssl','dgst','-sha256','-sign',str(key),'-out',str(tmp_path/'tests.sig'),str(payload)],check=True,capture_output=True)
    assert m.verify(tmp_path,SHA,pub)['run_id']==123
    with pytest.raises(ValueError):m.verify(tmp_path,'b'*40,pub)
    payload.write_text(payload.read_text()+' ')
    with pytest.raises(ValueError):m.verify(tmp_path,SHA,pub)
    payload.unlink()
    with pytest.raises(ValueError):m.verify(tmp_path,SHA,pub)
