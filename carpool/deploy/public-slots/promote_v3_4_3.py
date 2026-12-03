"""Site-only email archive migration; preserve mirror and worker processes."""
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production')
tag='v3.4.3';sha='ce9ee8a78e832e88c9da503fd20c659df5b6b628'
image='chatshare-public-site:'+sha
meta=json.loads(subprocess.check_output(['docker','image','inspect',image]))[0]
assert meta['Config']['Labels']['org.opencontainers.image.revision']==sha
old=json.loads(subprocess.check_output(['docker','inspect','chatshare-public-production-site-1']))[0]
assert old['Config']['Labels']['org.opencontainers.image.revision']=='aac5dae931c32ea198b58a35bcfc91737c0a89cb'
release=root/'releases'/tag;release.mkdir(mode=0o700,exist_ok=False)
for name in ['.env','compose.yml','compose.cutover.yml']:
 shutil.copyfile(root/name,release/name);(release/name).chmod(0o600)
(release/'prior-site.json').write_text(json.dumps({'image':old['Image'],'revision':old['Config']['Labels']['org.opencontainers.image.revision']}))
c=sqlite3.connect(root/'site-state/public.sqlite3');b=sqlite3.connect(release/'before.sqlite3');c.backup(b);assert b.execute('PRAGMA quick_check').fetchone()[0]=='ok';b.close();c.close();(release/'before.sqlite3').chmod(0o600)
subprocess.run(['docker','tag',image,'chatshare-public-site:'+tag],check=True)
p=root/'.env';lines=[line for line in p.read_text().splitlines() if not line.startswith('PUBLIC_REVISION=')];p.write_text('\n'.join(lines+['PUBLIC_REVISION='+tag])+'\n');p.chmod(0o600)
args=['docker','compose','-f','compose.yml','-f','compose.cutover.yml','--profile','cutover']
with (release/'deploy.log').open('w') as f:
 subprocess.run(args+['config','--quiet'],cwd=root,stdout=f,stderr=f,check=True)
 subprocess.run(args+['up','-d','--no-deps','--timeout','30','site'],cwd=root,stdout=f,stderr=f,check=True)
print(json.dumps({'tag':tag,'sha':sha,'image':meta['Id'],'mirror_worker_unchanged':True}))
