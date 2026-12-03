"""Promote tested CSS, resume-stream and stale-recovery corrections only."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');release=root/'releases/v3.4.1';sha=sys.argv[1]
assert len(sha)==40 and all(ch in '0123456789abcdef' for ch in sha)
old={};images={}
for name in ['site','mirror','worker']:
 current=json.loads(subprocess.check_output(['docker','inspect','chatshare-public-production-'+name+'-1']))[0]
 assert current['Config']['Labels']['org.opencontainers.image.revision']=='a463656d14a0a3938dc9194bcf87db601306e672'
 old[name]={'image':current['Image'],'revision':current['Config']['Labels']['org.opencontainers.image.revision']}
 image=json.loads(subprocess.check_output(['docker','image','inspect','chatshare-public-'+name+':'+sha]))[0]
 assert image['Config']['Labels']['org.opencontainers.image.revision']==sha
 images[name]=image['Id']
c=sqlite3.connect(root/'site-state/public.sqlite3')
assert not c.execute("SELECT 1 FROM public_slot_operations WHERE state IN ('queued','running')").fetchone()
assert not c.execute("SELECT 1 FROM chrome_imports WHERE state NOT IN ('committed','cancelled','expired','failed')").fetchone()
release.mkdir(mode=0o700,exist_ok=False)
b=sqlite3.connect(release/'before.sqlite3');c.backup(b);b.close();c.close();(release/'before.sqlite3').chmod(0o600)
for n in ['compose.yml','compose.cutover.yml','.env']:
 (release/n).write_bytes((root/n).read_bytes());(release/n).chmod(0o600)
(release/'prior.json').write_text(json.dumps(old));(release/'identity.json').write_text(json.dumps({'sha':sha,'images':images}))
for name in images:subprocess.run(['docker','tag','chatshare-public-'+name+':'+sha,'chatshare-public-'+name+':v3.4.1'],check=True)
p=root/'.env';lines=[line for line in p.read_text().splitlines() if not line.startswith(('PUBLIC_REVISION=','PUBLIC_MIRROR_REVISION=','PUBLIC_WORKER_REVISION='))]
p.write_text('\n'.join(lines+['PUBLIC_REVISION=v3.4.1','PUBLIC_MIRROR_REVISION=v3.4.1','PUBLIC_WORKER_REVISION=v3.4.1'])+'\n');p.chmod(0o600)
args=['docker','compose','-f','compose.yml','-f','compose.cutover.yml','--profile','cutover']
with (release/'deploy.log').open('w') as out:
 subprocess.run(args+['config','--quiet'],cwd=root,stdout=out,stderr=out,check=True)
 subprocess.run(args+['stop','--timeout','30','worker'],cwd=root,stdout=out,stderr=out,check=True)
 subprocess.run(args+['up','-d','--no-deps','--timeout','30','site','mirror'],cwd=root,stdout=out,stderr=out,check=True)
 subprocess.run(args+['up','-d','--no-deps','worker'],cwd=root,stdout=out,stderr=out,check=True)
print(json.dumps({'tag':'v3.4.1','sha':sha,'images':images,'production_smoke_required':True}))
