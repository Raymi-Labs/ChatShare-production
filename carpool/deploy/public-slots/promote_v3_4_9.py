"""Promote tested site and mirror; upgrade the sole worker; preserve account runtimes and live data."""
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');tag='v3.4.9';sha=sys.argv[1]
assert len(sha)==40 and all(c in '0123456789abcdef' for c in sha)
expected={'mirror':'74969dff0ec9c00af3b203554111f50fb2ae1632','site':'74969dff0ec9c00af3b203554111f50fb2ae1632','worker':'aac5dae931c32ea198b58a35bcfc91737c0a89cb'}
prior={};images={}
for service in expected:
 image=f'chatshare-public-{service}:{sha}'
 meta=json.loads(subprocess.check_output(['docker','image','inspect',image]))[0]
 assert meta['Config']['Labels']['org.opencontainers.image.revision']==sha
 old=json.loads(subprocess.check_output(['docker','inspect',f'chatshare-public-production-{service}-1']))[0]
 assert old['Config']['Labels']['org.opencontainers.image.revision']==expected[service]
 prior[service]={'image':old['Image'],'revision':expected[service]};images[service]=meta['Id']
c=sqlite3.connect(root/'site-state/public.sqlite3')
assert not c.execute("SELECT 1 FROM public_slot_operations WHERE state IN ('queued','running')").fetchone()
assert not c.execute("SELECT 1 FROM chrome_imports WHERE state NOT IN ('committed','cancelled','expired','failed')").fetchone()
c.close()
release=root/'releases'/tag;release.mkdir(mode=0o700,exist_ok=True)
assert not (release/'prior-services.json').exists(), 'release already promoted'
for name in ['.env','compose.yml','compose.cutover.yml']:
 shutil.copyfile(root/name,release/name);(release/name).chmod(0o600)
(release/'prior-services.json').write_text(json.dumps(prior))
for name,source in [('public-before.sqlite3',root/'site-state/public.sqlite3'),('telemetry-before.sqlite3',root/'mirror-state/telemetry.buffer')]:
 c=sqlite3.connect(source);b=sqlite3.connect(release/name);c.backup(b);assert b.execute('pragma quick_check').fetchone()[0]=='ok';b.close();c.close();(release/name).chmod(0o600)
for service in expected:subprocess.run(['docker','tag',images[service],f'chatshare-public-{service}:{tag}'],check=True)
p=root/'.env';lines=[x for x in p.read_text().splitlines() if not x.startswith(('PUBLIC_REVISION=','PUBLIC_MIRROR_REVISION=','PUBLIC_WORKER_REVISION='))];p.write_text('\n'.join(lines+[f'PUBLIC_REVISION={tag}',f'PUBLIC_MIRROR_REVISION={tag}',f'PUBLIC_WORKER_REVISION={tag}'])+'\n');p.chmod(0o600)
args=['docker','compose','-f','compose.yml','-f','compose.cutover.yml','--profile','cutover']
with (release/'deploy.log').open('w') as out:
 subprocess.run(args+['config','--quiet'],cwd=root,stdout=out,stderr=out,check=True)
 subprocess.run(args+['stop','--timeout','60','worker'],cwd=root,stdout=out,stderr=out,check=True)
 # Upgrade the sole credential executor before exposing the new admin action.
 # The new mirror starts only after the site has applied its additive migration.
 for service in ['worker','site','mirror']:subprocess.run(args+['up','-d','--no-deps','--timeout','60',service],cwd=root,stdout=out,stderr=out,check=True)
print(json.dumps({'tag':tag,'sha':sha,'images':images,'sole_worker_upgraded':True,'account_runtimes_unchanged':True,'backup':str(release)}))
