"""Retain compressed JUnit in CI logs without relying on artifact storage quota."""
import base64
import gzip
import hashlib
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

p=Path(sys.argv[1]);raw=p.read_bytes()
root=ET.fromstring(raw)
suites=[root] if root.tag=='testsuite' else list(root.iter('testsuite'))
report={key:sum(int(s.get(key,0)) for s in suites) for key in ['tests','failures','errors','skipped']}
report.update(sha=os.environ['GITHUB_SHA'],junit_sha256=hashlib.sha256(raw).hexdigest())
print('CHATSHARE_TEST_REPORT '+json.dumps(report,sort_keys=True))
print('CHATSHARE_JUNIT_GZIP_BASE64 '+base64.b64encode(gzip.compress(raw,mtime=0)).decode())
with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as f:
    f.write('```json\n'+json.dumps(report,indent=2)+'\n```\n')
if not report['tests'] or report['failures'] or report['errors'] or report['skipped']:
    raise SystemExit('suite_not_fully_passed')
