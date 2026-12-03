"""Promote verified recovery-attempt backoff; only the existing worker changes."""
from pathlib import Path
import json
import sqlite3
import subprocess

root = Path('/home/ubuntu/chatshare-public-benefit/production')
sha = '299e0416ec40c1d96a74adb7478f1c905ffcdbeb'
tag = 'v3.3.3'
release = root / 'releases' / tag
meta = json.loads(subprocess.check_output(['docker','image','inspect','chatshare-public-worker:'+sha]))[0]
assert meta['Config']['Labels']['org.opencontainers.image.revision'] == sha
old = json.loads(subprocess.check_output(['docker','inspect','chatshare-public-production-worker-1']))[0]
assert old['Config']['Labels']['org.opencontainers.image.revision'] == 'd8630962b81148a67384e78bfece5087405f6979'
c = sqlite3.connect(root/'site-state/public.sqlite3')
assert not c.execute("SELECT 1 FROM public_slot_operations WHERE state IN ('queued','running')").fetchone()
assert not c.execute("SELECT 1 FROM chrome_imports WHERE state NOT IN ('committed','cancelled','expired','failed')").fetchone()
# A failed preflight may have saved a backup before any deployment mutation.
resume = release.exists()
release.mkdir(mode=0o700,exist_ok=True)
if not resume:
 b = sqlite3.connect(release/'before.sqlite3');c.backup(b);b.close();(release/'before.sqlite3').chmod(0o600)
else:
 assert (release/'before.sqlite3').exists()
c.close()
for name in ['compose.yml','compose.cutover.yml','.env']:
 if not (release/name).exists():
  (release/name).write_bytes((root/name).read_bytes());(release/name).chmod(0o600)
(release/'prior-worker.json').write_text(json.dumps({'image':old['Image'],'revision':old['Config']['Labels']['org.opencontainers.image.revision']}))
subprocess.run(['docker','tag','chatshare-public-worker:'+sha,'chatshare-public-worker:'+tag],check=True)
p=root/'compose.cutover.yml';s=p.read_text();needle='chatshare-public-worker:${PUBLIC_REVISION:?full immutable Git SHA required}'
assert s.count(needle)==1
p.write_text(s.replace(needle,'chatshare-public-worker:${PUBLIC_WORKER_REVISION:?immutable worker identity required}'))
p=root/'.env';s=[x for x in p.read_text().splitlines() if not x.startswith('PUBLIC_WORKER_REVISION=')];p.write_text('\n'.join(s+['PUBLIC_WORKER_REVISION='+tag])+'\n');p.chmod(0o600)
with (release/'deploy.log').open('w') as f:
 subprocess.run(['docker','compose','-f','compose.yml','-f','compose.cutover.yml','--profile','cutover','up','-d','--no-deps','--timeout','30','worker'],cwd=root,stdout=f,stderr=f,check=True)
print(json.dumps({'tag':tag,'worker_sha':sha,'image':meta['Id'],'site_mirror_runtime_restarted':False}))
