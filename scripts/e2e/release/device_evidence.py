"""Validate human device evidence without pretending desktop emulation is a phone."""
import hashlib
import json
from pathlib import Path


def verify(path, *, run, version, case):
    path=Path(path)
    data=json.loads(path.read_text())
    if data.get('run')!=run or data.get('version')!=version or data.get('case')!=case:
        raise ValueError('Device evidence belongs to a different run/version/case')
    if data.get('result')!='PASS' or not data.get('observed_at'):
        raise ValueError('Missing actual observation/result')
    for key in ('device','browser','network','operator'):
        if not isinstance(data.get(key),str) or not data[key].strip():raise ValueError('Missing '+key)
    if case=='REAL-MOBILE' and data.get('physical_device') is not True:
        raise ValueError('A physical device is required')
    if case=='MOBILE-WEBKIT' and data.get('engine')!='WebKit':
        raise ValueError('WebKit evidence required')
    required={'free','trial-plus','paid-plus','paid-pro','history-reload','download','logout'}
    checks=data.get('checks',{})
    if any(checks.get(key)!='PASS' for key in required):raise ValueError('Missing device path proof')
    files=data.get('artifacts',[])
    if not files:raise ValueError('Screenshots/video evidence required')
    for item in files:
        artifact=(path.parent/item['path']).resolve()
        if not artifact.is_file() or artifact.stat().st_size==0:raise ValueError('Missing evidence artifact')
        if hashlib.sha256(artifact.read_bytes()).hexdigest()!=item.get('sha256'):raise ValueError('Device artifact hash mismatch')
    return data
