import importlib.util
from pathlib import Path

s=importlib.util.spec_from_file_location('edge_empty_tls',Path(__file__).parents[1]/'deploy/maintenance/edge_empty_tls.py')
m=importlib.util.module_from_spec(s);s.loader.exec_module(m)

def test_pre_upstream_bad_request_missing_tls_metadata():
    row=dict(status=400,session='',verify='',connect='-',header='')
    assert m.normalize(row)==dict(row,session='.',verify='NONE')
    assert row['verify']==''

def test_no_normalization_of_success_or_partial_invalid_or_upstream():
    base=dict(status=400,session='',verify='',connect='-',header='')
    for change in [dict(status=200),dict(verify='FAILED'),dict(session='r'),dict(connect='0.02')]:
        row=dict(base,**change);assert m.normalize(row) is row
