"""Preview by default; roll back only the mirror without replacing queue/business data."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');release=root/'releases/v3.4.12'
prior=json.loads((release/'prior-mirror.json').read_text());c=sqlite3.connect(root/'site-state/public.sqlite3')
n=c.execute("SELECT count(*) FROM pb_tasks WHERE state='running'").fetchone()[0];c.close()
print(json.dumps({'prior':prior,'unfinished_tasks':n,'task_records_and_log_queue_preserved':True}))
if '--apply' not in sys.argv:raise SystemExit(0)
assert not n or '--allow-interruption' in sys.argv,'explicit acknowledgement needed for interrupting residual connections'
subprocess.run(['docker','image','inspect',prior['image']],check=True,stdout=subprocess.DEVNULL)
override=release/'rollback-mirror.json';override.write_text(json.dumps({'services':{'mirror':{'image':prior['image']}}}))
with (release/'rollback.log').open('w') as out:subprocess.run(['docker','compose','-f','compose.yml','-f','compose.cutover.yml','-f',str(override),'--profile','cutover','up','-d','--no-deps','--timeout','20','mirror'],cwd=root,stdout=out,stderr=out,check=True)
print(json.dumps({'rolled_back':True,'production_smoke_required':True}))
