"""Promote verified email queue and incident fixes; exact immutable v3.4.0 only."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

root=Path('/home/ubuntu/chatshare-public-benefit/production');tag='v3.4.0';sha=sys.argv[1]
assert len(sha)==40 and all(c in '0123456789abcdef' for c in sha)
release=root/'releases'/tag
old={};images={}
expected={'site':'d8630962b81148a67384e78bfece5087405f6979','mirror':'c705c62e8412444bf6e0934943a38ecfd234eb2b','worker':'299e0416ec40c1d96a74adb7478f1c905ffcdbeb'}
for name in expected:
 obj=json.loads(subprocess.check_output(['docker','image','inspect','chatshare-public-'+name+':'+sha]))[0]
 assert obj['Config']['Labels']['org.opencontainers.image.revision']==sha
 if name in ('site','worker'):assert int(obj['Config']['Labels']['chatshare.schema_max'])>=29
 images[name]=obj['Id']
 current=json.loads(subprocess.check_output(['docker','inspect','chatshare-public-production-'+name+'-1']))[0]
 assert current['Config']['Labels']['org.opencontainers.image.revision']==expected[name]
 old[name]={'image':current['Image'],'revision':expected[name]}
c=sqlite3.connect(root/'site-state/public.sqlite3')
assert not c.execute("SELECT 1 FROM public_slot_operations WHERE state IN ('queued','running')").fetchone()
assert not c.execute("SELECT 1 FROM chrome_imports WHERE state NOT IN ('committed','cancelled','expired','failed')").fetchone()
release.mkdir(mode=0o700,exist_ok=False)
b=sqlite3.connect(release/'before.sqlite3');c.backup(b);b.close();c.close();(release/'before.sqlite3').chmod(0o600)
for name in ['compose.yml','compose.cutover.yml','.env']:
 (release/name).write_bytes((root/name).read_bytes());(release/name).chmod(0o600)
(release/'prior.json').write_text(json.dumps(old));(release/'identity.json').write_text(json.dumps({'sha':sha,'tag':tag,'images':images}))
source={k:v for line in Path('/opt/carpool/secrets.env').read_text().splitlines() if '=' in line for k,v in [line.split('=',1)]}
values={'SMTP_'+k:source.get('SMTP_'+k) or source.get('CARPOOL_SMTP_'+k) for k in ['HOST','PORT','USER','PASSWORD','FROM','SSL']}
assert all(values.values())
p=root/'queue-mail.env';p.write_text(''.join(k+'='+v+'\n' for k,v in values.items()));p.chmod(0o600)
for name in images:subprocess.run(['docker','tag','chatshare-public-'+name+':'+sha,'chatshare-public-'+name+':'+tag],check=True)
# Persist service-specific version references; no mutable tag is moved.
p=root/'.env';s=[line for line in p.read_text().splitlines() if not line.startswith(('PUBLIC_REVISION=','PUBLIC_MIRROR_REVISION=','PUBLIC_WORKER_REVISION='))]
p.write_text('\n'.join(s+['PUBLIC_REVISION='+tag,'PUBLIC_MIRROR_REVISION='+tag,'PUBLIC_WORKER_REVISION='+tag])+'\n');p.chmod(0o600)
p=root/'compose.yml';s=p.read_text();needle='    env_file: [./secrets.env]';assert s.count(needle)==2
s=s.replace(needle,'    env_file: [./secrets.env, ./queue-mail.env]',1)
needle='      CARPOOL_ORIGIN:';assert s.count(needle)==1
s=s.replace(needle,'      FORWARDED_ALLOW_IPS: "172.28.0.1,155.103.118.155"\n'+needle);p.write_text(s)
args=['docker','compose','-f','compose.yml','-f','compose.cutover.yml','--profile','cutover']
with (release/'deploy.log').open('w') as out:
 subprocess.run(args+['config','--quiet'],cwd=root,stdout=out,stderr=out,check=True)
 # Old worker must not write while site applies schema29.
 subprocess.run(args+['stop','--timeout','30','worker'],cwd=root,stdout=out,stderr=out,check=True)
 subprocess.run(args+['up','-d','--no-deps','--timeout','30','site','mirror'],cwd=root,stdout=out,stderr=out,check=True)
 subprocess.run(args+['up','-d','--no-deps','worker'],cwd=root,stdout=out,stderr=out,check=True)
print(json.dumps({'tag':tag,'sha':sha,'images':images,'runtime_slots_restarted':False,'production_smoke_required':True}))
