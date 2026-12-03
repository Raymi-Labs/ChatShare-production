"""Application-only rollback, preserves schema28/worker/controller and all new data."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');release=root/'releases/v3.3.0'
prior=json.loads((release/'prior-images.json').read_text());c=sqlite3.connect(root/'site-state/public.sqlite3')
running=c.execute("SELECT count(*) FROM pb_tasks WHERE state='running'").fetchone()[0]
assert not c.execute("SELECT 1 FROM public_slot_operations WHERE state IN ('queued','running')").fetchone(),'wait for management operations'
assert not c.execute("SELECT 1 FROM chrome_imports WHERE state NOT IN ('committed','failed','expired','cancelled')").fetchone(),'wait for imports'
c.close()
for n in ['site','mirror']:
 subprocess.run(['docker','image','inspect',prior[n]['image']],stdout=subprocess.DEVNULL,check=True)
print(json.dumps({'mode':'application-only','database_preserved':True,'worker_controller_preserved':True,'prior':prior,'unfinished_tasks':running}))
if '--apply' not in sys.argv:raise SystemExit(0)
assert not running or '--allow-interruption' in sys.argv,'explicitly acknowledge interrupting residual connections; task records are preserved'
override=release/'rollback-app.json';override.write_text(json.dumps({'services':{n:{'image':prior[n]['image']} for n in ['site','mirror']}}))
with (release/'rollback.log').open('w') as log:subprocess.run(['docker','compose','-f','compose.yml','-f','compose.cutover.yml','-f',str(override),'--profile','cutover','up','-d','--no-deps','--timeout','20','site','mirror'],cwd=root,stdout=log,stderr=log,check=True)
print(json.dumps({'rolled_back':True,'next':'production browser smoke required; new slot UI unavailable until repaired'}))
