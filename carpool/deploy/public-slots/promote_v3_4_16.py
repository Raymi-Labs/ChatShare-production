"""Promote tested site and mirror; preserve worker, account runtimes and live data."""
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');tag='v3.4.16';sha='9bfdf6781722d4a0f6e876aef6f97e04942a2b87'
assert len(sha)==40 and all(c in '0123456789abcdef' for c in sha)
expected={'mirror':'5f81c26edfacef4bee4f618523788bef9e959d46','site':'5f81c26edfacef4bee4f618523788bef9e959d46'}
# Schema33 is additive feedback tables only; old worker runtime compatibility
# is tested separately. No generic release_set label bypass or schema downgrade.
c=sqlite3.connect(root/'site-state/public.sqlite3')
assert c.execute('select max(version) from schema_migrations').fetchone()[0]==33
assert c.execute('pragma quick_check').fetchone()[0]=='ok';c.close()
prior={};images={} 
for service in expected:
 image=f'chatshare-public-{service}:{sha}'
 meta=json.loads(subprocess.check_output(['docker','image','inspect',image]))[0]
 assert meta['Config']['Labels']['org.opencontainers.image.revision']==sha
 old=json.loads(subprocess.check_output(['docker','inspect',f'chatshare-public-production-{service}-1']))[0]
 assert old['Config']['Labels']['org.opencontainers.image.revision']==expected[service]
 prior[service]={'image':old['Image'],'revision':expected[service]};images[service]=meta['Id']
release=root/'releases'/tag;release.mkdir(mode=0o700,exist_ok=False)
for name in ['.env','compose.yml','compose.cutover.yml']:
 shutil.copyfile(root/name,release/name);(release/name).chmod(0o600)
(release/'prior-services.json').write_text(json.dumps(prior))
for name,source in [('public-before.sqlite3',root/'site-state/public.sqlite3'),('telemetry-before.sqlite3',root/'mirror-state/telemetry.buffer')]:
 c=sqlite3.connect(source);b=sqlite3.connect(release/name);c.backup(b);assert b.execute('pragma quick_check').fetchone()[0]=='ok';b.close();c.close();(release/name).chmod(0o600)
for service in expected:subprocess.run(['docker','tag',images[service],f'chatshare-public-{service}:{tag}'],check=True)
p=root/'.env';lines=[x for x in p.read_text().splitlines() if not x.startswith(('PUBLIC_REVISION=','PUBLIC_MIRROR_REVISION='))];p.write_text('\n'.join(lines+[f'PUBLIC_REVISION={tag}',f'PUBLIC_MIRROR_REVISION={tag}'])+'\n');p.chmod(0o600)
args=['docker','compose','-f','compose.yml','-f','compose.cutover.yml','--profile','cutover']
with (release/'deploy.log').open('w') as out:
 subprocess.run(args+['config','--quiet'],cwd=root,stdout=out,stderr=out,check=True)
 for service in ['site','mirror']:subprocess.run(args+['up','-d','--no-deps','--timeout','60',service],cwd=root,stdout=out,stderr=out,check=True)
print(json.dumps({'tag':tag,'sha':sha,'images':images,'worker_and_runtime_unchanged':True,'backup':str(release)}))
