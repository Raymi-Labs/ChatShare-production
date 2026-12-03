"""The release command must not certify missing or stale material."""
import importlib.util
from pathlib import Path

spec=importlib.util.spec_from_file_location('release_gate',Path(__file__).resolve().parents[1]/'scripts/e2e/release/gate.py')
gate=importlib.util.module_from_spec(spec);spec.loader.exec_module(gate)

def test_missing_case_is_not_pass():
    assert gate.verdict(['trial'],{})['failures']==[{'case':'trial','status':'NOT_RUN'}]

def test_upstream_failure_and_baseline_are_not_pass():
    for status in ['FAIL','BLOCKED','BASELINE','NOT_RUN']:
        assert not gate.verdict(['trial'],{'trial':{'status':status}})['passed']

def test_pass_requires_existing_evidence(tmp_path):
    evidence=tmp_path/'result.json'
    result={'trial':{'status':'PASS','evidence':str(evidence)}}
    assert not gate.verdict(['trial'],result)['passed']
    evidence.write_text('{}')
    assert gate.verdict(['trial'],result)['passed']

def test_na_needs_basis():
    assert not gate.verdict(['x'],{'x':{'status':'N/A'}})['passed']
    assert gate.verdict(['x'],{'x':{'status':'N/A','basis':'documented unsupported capability'}})['passed']


def test_physical_evidence_requires_version_and_file_hash(tmp_path):
    import hashlib
    import json
    spec = importlib.util.spec_from_file_location('device_evidence', Path(__file__).resolve().parents[1]/'scripts/e2e/release/device_evidence.py')
    device = importlib.util.module_from_spec(spec); spec.loader.exec_module(device)
    proof=tmp_path/'screen.png';proof.write_bytes(b'actual-test-fixture-image')
    data={'run':'r','version':'v','case':'REAL-MOBILE','result':'PASS','observed_at':'2026-09-29',
          'device':'test device','browser':'Safari','network':'cellular','operator':'tester','physical_device':True,
          'checks':dict.fromkeys(['free','trial-plus','paid-plus','paid-pro','history-reload','download','logout'],'PASS'),
          'artifacts':[{'path':'screen.png','sha256':hashlib.sha256(proof.read_bytes()).hexdigest()}]}
    file=tmp_path/'device.json';file.write_text(json.dumps(data))
    assert device.verify(file,run='r',version='v',case='REAL-MOBILE')
    import pytest
    with pytest.raises(ValueError,match='different'):device.verify(file,run='r',version='another',case='REAL-MOBILE')
    proof.write_bytes(b'changed')
    with pytest.raises(ValueError,match='hash'):device.verify(file,run='r',version='v',case='REAL-MOBILE')
