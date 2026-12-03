"""Preview application rollback; no database downgrade and no silent reservation loss."""
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');release=root/'releases/v3.4.0'
prior=json.loads((release/'prior.json').read_text())
c=sqlite3.connect('file:'+str(root/'site-state/public.sqlite3')+'?mode=ro',uri=True)
held=c.execute("SELECT count(*) FROM pb_queue WHERE state='reserved' AND expires_at>?",(int(time.time()),)).fetchone()[0]
waiting=c.execute("SELECT count(*) FROM pb_queue WHERE state IN ('pending','waiting')").fetchone()[0]
tasks=c.execute("SELECT count(*) FROM pb_tasks WHERE state='running'").fetchone()[0];c.close()
print(json.dumps({'prior':prior,'live_reservations':held,'waiting_or_unconfirmed':waiting,'running_tasks':tasks,'schema29_worker_retained':True,'database_restored':False}))
if '--apply' not in sys.argv:raise SystemExit(0)
assert not held, 'Wait for reservations to expire; never silently discard a promised seat'
assert not waiting or '--allow-queue-pause' in sys.argv, 'Explicit acknowledgement required for pausing pending email queues'
assert not tasks or '--allow-interruption' in sys.argv, 'Explicit acknowledgement required for active connections'
# Stop the queue producer before the final reservation check to close the race.
args=['docker','compose','-f','compose.yml','-f','compose.cutover.yml','--profile','cutover']
subprocess.run(args+['stop','--timeout','30','site'],cwd=root,check=True,stdout=subprocess.DEVNULL)
c=sqlite3.connect('file:'+str(root/'site-state/public.sqlite3')+'?mode=ro',uri=True)
held=c.execute("SELECT count(*) FROM pb_queue WHERE state='reserved' AND expires_at>?",(int(time.time()),)).fetchone()[0];c.close()
if held:
 subprocess.run(args+['start','site'],cwd=root,check=True,stdout=subprocess.DEVNULL)
 raise SystemExit('Reservation appeared during preflight; original site restarted, rollback refused')
override=release/'rollback.json';override.write_text(json.dumps({'services':{n:{'image':prior[n]['image']} for n in ['site','mirror']}}))
with (release/'rollback.log').open('w') as out:
 subprocess.run(['docker','compose','-f','compose.yml','-f','compose.cutover.yml','-f',str(override),'--profile','cutover','up','-d','--no-deps','--timeout','30','site','mirror'],cwd=root,stdout=out,stderr=out,check=True)
print(json.dumps({'rolled_back':True,'queue_paused':True,'production_smoke_required':True}))
