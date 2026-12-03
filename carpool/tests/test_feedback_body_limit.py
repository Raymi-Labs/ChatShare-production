import importlib.util
from pathlib import Path

import pytest

spec=importlib.util.spec_from_file_location('feedback_body_limit',Path(__file__).parents[1]/'deploy/maintenance/feedback_body_limit.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)


def test_feedback_only_preserves_proxy_and_other_body_limits():
    original='''server {
    client_max_body_size 1m;
    location / {
        proxy_pass http://127.0.0.1:60432;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
    }
}
'''
    changed=m.patched(original)
    assert changed.count('client_max_body_size 1m;')==1
    assert changed.count('client_max_body_size 10m;')==1
    assert changed.count('proxy_set_header X-Forwarded-Proto https;')==2
    assert original.split('    location / {')[1] == changed.split('    location / {')[1]
    with pytest.raises(ValueError):m.patched(changed)
