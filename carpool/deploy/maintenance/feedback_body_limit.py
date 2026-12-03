"""Increase only the production feedback endpoint to its existing 10 MiB contract."""
import hashlib
import subprocess
from pathlib import Path


def patched(text):
    if 'location = /feedback {' in text:
        raise ValueError('existing_feedback_location_requires_inspection')
    start=text.index('    location / {', text.index('client_max_body_size 1m;'))
    end=text.index('\n    }',start)+len('\n    }')
    original=text[start:end]
    if 'proxy_pass http://127.0.0.1:60432;' not in original:
        raise ValueError('unexpected_feedback_upstream')
    endpoint=original.replace('location / {','location = /feedback {\n        client_max_body_size 10m;',1)
    return text[:start]+endpoint+'\n\n'+text[start:]


def apply(path,backup):
    path=Path(path).resolve();backup=Path(backup)
    before=path.read_bytes();after=patched(before.decode()).encode()
    backup.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with backup.open('xb') as f:f.write(before)
    backup.chmod(0o600)
    try:
        path.write_bytes(after)
        subprocess.run(['nginx','-t'],check=True,capture_output=True)
        subprocess.run(['systemctl','reload','nginx'],check=True,capture_output=True)
    except Exception:
        path.write_bytes(before)
        subprocess.run(['nginx','-t'],check=True,capture_output=True)
        subprocess.run(['systemctl','reload','nginx'],check=True,capture_output=True)
        raise
    return {'before_sha256':hashlib.sha256(before).hexdigest(),'after_sha256':hashlib.sha256(after).hexdigest()}


if __name__=='__main__':
    import argparse
    import json
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config',required=True);p.add_argument('--backup',required=True)
    a=p.parse_args();print(json.dumps(apply(a.config,a.backup)))
