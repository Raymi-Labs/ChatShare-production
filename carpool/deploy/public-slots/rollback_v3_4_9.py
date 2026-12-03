"""Preview by default; restore previous service images without reverting databases."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');release=root/'releases/v3.4.9'
prior=json.loads((release/'prior-services.json').read_text());c=sqlite3.connect(root/'site-state/public.sqlite3');n=c.execute("select count(*) from pb_tasks where state='running'").fetchone()[0];c.close()
print(json.dumps({'prior':prior,'unfinished_tasks':n,'preserves_all_business_data':True}))
if '--apply' not in sys.argv:raise SystemExit(0)
c=sqlite3.connect(root/'site-state/public.sqlite3')
assert not c.execute("SELECT 1 FROM chrome_imports WHERE state NOT IN ('committed','cancelled','expired','failed')").fetchone()
assert not c.execute("SELECT 1 FROM public_slot_operations WHERE state IN ('queued','running')").fetchone()
c.close()
assert not n or '--allow-interruption' in sys.argv
for v in prior.values():subprocess.run(['docker','image','inspect',v['image']],stdout=subprocess.DEVNULL,check=True)
p=release/'rollback-services.json';p.write_text(json.dumps({'services':{k:{'image':v['image']} for k,v in prior.items()}}))
with (release/'rollback.log').open('w') as out:subprocess.run(['docker','compose','-f','compose.yml','-f','compose.cutover.yml','-f',str(p),'--profile','cutover','up','-d','--no-deps','--timeout','60','site','mirror','worker'],cwd=root,stdout=out,stderr=out,check=True)
print('rollback_complete_production_smoke_required')
