"""Preview worker-only rollback; preserve business state and runtime slots."""
from pathlib import Path
import json
import sqlite3
import subprocess
import sys

root = Path('/home/ubuntu/chatshare-public-benefit/production')
release = root / 'releases/v3.3.3'
prior = json.loads((release / 'prior-worker.json').read_text())
conn = sqlite3.connect('file:' + str(root / 'site-state/public.sqlite3') + '?mode=ro', uri=True)
active = conn.execute("SELECT count(*) FROM public_slot_operations WHERE state IN ('queued','running')").fetchone()[0]
imports = conn.execute("SELECT count(*) FROM chrome_imports WHERE state NOT IN ('committed','cancelled','expired','failed')").fetchone()[0]
conn.close()
print(json.dumps({'prior': prior, 'active_operations': active, 'active_imports': imports,
                  'business_data_and_slot_runtimes_preserved': True,
                  'warning': 'Prior worker retries failed exports every cycle.'}))
if '--apply' not in sys.argv:
    raise SystemExit(0)
assert not active and not imports, 'Refuse rollback during slot operations or imports'
subprocess.run(['docker', 'image', 'inspect', prior['image']], check=True, stdout=subprocess.DEVNULL)
override = release / 'rollback-worker.json'
override.write_text(json.dumps({'services': {'worker': {'image': prior['image']}}}))
with (release / 'rollback.log').open('w') as out:
    subprocess.run(['docker', 'compose', '-f', 'compose.yml', '-f', 'compose.cutover.yml',
                    '-f', str(override), '--profile', 'cutover', 'up', '-d', '--no-deps',
                    '--timeout', '30', 'worker'], cwd=root, stdout=out, stderr=out, check=True)
print(json.dumps({'rolled_back': True, 'production_smoke_required': True}))
