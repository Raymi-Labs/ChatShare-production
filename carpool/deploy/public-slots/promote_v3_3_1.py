"""Version-specific logging patch. Keep site/worker and all runtime instances running."""
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

base=Path('/home/ubuntu/chatshare-public-benefit');root=base/'production';tag='v3.3.1';sha='57c449844016ba1e7302a75c86ca8f153bfa1555'
image='chatshare-public-mirror:'+sha
meta=json.loads(subprocess.check_output(['docker','image','inspect',image]))[0]
assert meta['Config']['Labels']['org.opencontainers.image.revision']==sha
old=json.loads(subprocess.check_output(['docker','inspect','chatshare-public-production-mirror-1']))[0]
assert old['Config']['Labels']['org.opencontainers.image.revision']=='d8630962b81148a67384e78bfece5087405f6979'
release=root/'releases'/tag
if release.exists():
 assert '--resume' in sys.argv,'inspect the previous attempt first'
 assert json.loads((release/'prior-mirror.json').read_text())['image']==old['Image']
 assert (release/'compose.yml').read_bytes()==(root/'compose.yml').read_bytes()
 assert (release/'.env').read_bytes()==(root/'.env').read_bytes()
else:
 release.mkdir(mode=0o700,exist_ok=False)
 for name in ['.env','compose.yml','compose.cutover.yml']:
  shutil.copyfile(root/name,release/name);(release/name).chmod(0o600)
 (release/'prior-mirror.json').write_text(json.dumps({'image':old['Image'],'revision':old['Config']['Labels']['org.opencontainers.image.revision']}))
 for name,source in [('telemetry-before.sqlite3',root/'mirror-state/telemetry.buffer'),('public-before.sqlite3',root/'site-state/public.sqlite3')]:
  c=sqlite3.connect(source);b=sqlite3.connect(release/name);c.backup(b);assert b.execute('PRAGMA quick_check').fetchone()[0]=='ok';b.close();c.close();(release/name).chmod(0o600)
subprocess.run(['docker','tag',image,'chatshare-public-mirror:'+tag],check=True)
compose=root/'compose.yml';text=compose.read_text();needle='chatshare-public-mirror:${PUBLIC_REVISION:?full immutable Git SHA required}'
assert text.count(needle)==1
compose.write_text(text.replace(needle,'chatshare-public-mirror:${PUBLIC_MIRROR_REVISION:?immutable release identity required}'))
env=root/'.env';lines=[x for x in env.read_text().splitlines() if not x.startswith('PUBLIC_MIRROR_REVISION=')];env.write_text('\n'.join(lines+['PUBLIC_MIRROR_REVISION='+tag])+'\n');env.chmod(0o600)
args=['docker','compose','-f','compose.yml','-f','compose.cutover.yml','--profile','cutover']
refs=subprocess.check_output(args+['config','--images'],cwd=root,text=True).splitlines();assert 'chatshare-public-mirror:'+tag in refs
with (release/'deploy.log').open('w') as f:subprocess.run(args+['up','-d','--no-deps','--timeout','20','mirror'],cwd=root,stdout=f,stderr=f,check=True)
print(json.dumps({'tag':tag,'mirror_sha':sha,'mirror_image':meta['Id'],'site_worker_restarted':False,'runtime_instances_restarted':False,'backup':str(release)}))
