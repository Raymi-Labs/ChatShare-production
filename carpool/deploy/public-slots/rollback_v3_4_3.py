"""Preview site rollback. Archive table/data stay intact; old site stops new archiving."""
import json
import subprocess
import sys
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');release=root/'releases/v3.4.3'
prior=json.loads((release/'prior-site.json').read_text())
print(json.dumps({'prior':prior,'preserve_schema_30_and_archive':True,'warning':'old site does not archive new submissions; short incident rollback only'}))
if '--apply' not in sys.argv:raise SystemExit(0)
assert '--acknowledge-archive-gap' in sys.argv
p=release/'rollback-site.json';p.write_text(json.dumps({'services':{'site':{'image':prior['image']}}}))
with (release/'rollback.log').open('w') as f:subprocess.run(['docker','compose','-f','compose.yml','-f','compose.cutover.yml','-f',str(p),'--profile','cutover','up','-d','--no-deps','site'],cwd=root,stdout=f,stderr=f,check=True)
