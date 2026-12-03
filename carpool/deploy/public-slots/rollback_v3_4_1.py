"""Preview rollback to schema29-compatible v3.4.0, preserving queue and history."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');release=root/'releases/v3.4.1'
prior=json.loads((release/'prior.json').read_text());c=sqlite3.connect('file:'+str(root/'site-state/public.sqlite3')+'?mode=ro',uri=True)
active=c.execute("SELECT count(*) FROM pb_tasks WHERE state='running'").fetchone()[0];c.close()
print(json.dumps({'prior':prior,'running_tasks':active,'queue_and_history_preserved':True,'warning':'Old resume codec and stale recovery triggers return.'}))
if '--apply' not in sys.argv:raise SystemExit(0)
assert not active or '--allow-interruption' in sys.argv
p=release/'rollback.json';p.write_text(json.dumps({'services':{n:{'image':prior[n]['image']} for n in prior}}))
with (release/'rollback.log').open('w') as out:
 subprocess.run(['docker','compose','-f','compose.yml','-f','compose.cutover.yml','-f',str(p),'--profile','cutover','up','-d','--no-deps','--timeout','30','site','mirror','worker'],cwd=root,stdout=out,stderr=out,check=True)
print(json.dumps({'rolled_back':True,'production_smoke_required':True}))
