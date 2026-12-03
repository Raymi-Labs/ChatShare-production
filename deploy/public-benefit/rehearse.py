"""Synthetic-only Docker cutover rehearsal; no production mounts or upstream calls."""
import argparse
import json
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--revision',required=True)
parser.add_argument('--source',required=True,help='Extracted checkout with carpool/tests')
parser.add_argument('--worker-image',required=True,help='Already-built immutable worker image')
parser.add_argument('--nginx-image',required=True,help='Already-present nginx image ID')
args=parser.parse_args()
sha=args.revision
image=args.worker_image
source=Path(args.source).resolve()
if len(sha)!=40 or any(c not in '0123456789abcdef' for c in sha):
 parser.error('revision must be a full Git SHA')
if not (source/'carpool/tests/conftest.py').is_file():
 parser.error('source must contain the matching V3 synthetic fixtures')
prefix='pb-flow-'+uuid.uuid4().hex[:8]
network=prefix+'-net'
names=[]

def run(args,**kw):
 r=subprocess.run(args,capture_output=True,text=True,timeout=kw.pop('timeout',60),**kw)
 if r.returncode:
  print(json.dumps({'command_failed':True,'synthetic_diagnostic':r.stderr[-1800:]}),flush=True)
  raise RuntimeError('Isolated drill command failed')
 return r
def docker(*args,**kw):return run(['docker',*args],**kw)
info=json.loads(docker('image','inspect',image).stdout)[0]
if info['Config'].get('Labels',{}).get('org.opencontainers.image.revision')!=sha:
 raise SystemExit('Worker image revision mismatch')
nginx=json.loads(docker('image','inspect',args.nginx_image).stdout)[0]['Id']
with tempfile.TemporaryDirectory(prefix='pb-flow-') as directory:
 root=Path(directory)
 def one(code):
  return docker('run','--rm','--network','none','--cpus','.5','--memory','512m','-v',directory+':/drill','-v',str(source/'carpool/tests')+':/checks/tests:ro','-e','PYTHONPATH=/app:/checks',image,'python','-c',code).stdout
 def service(label,command,env):
  name=prefix+'-'+label;names.append(name)
  args=['run','-d','--name',name,'--network',network,'--network-alias',label,'--cpus','.5','--memory','512m','-v',directory+':/drill']
  for k,v in env.items():args+=['-e',k+'='+v]
  docker(*args,image,*command)
  return name
 def probe(path,expected):
  for _ in range(40):
   r=subprocess.run(['docker','exec',prefix+'-edge','wget','-S','-O','/dev/null','http://127.0.0.1'+path],capture_output=True,text=True,timeout=5)
   import re
   found=re.findall(r'HTTP/\S+ (\d+)',r.stderr)
   if found and int(found[0])==expected:return
   time.sleep(.25)
  raise RuntimeError('Unexpected status for '+path+' expected '+str(expected))
 def route(target):
  (root/'nginx.conf').write_text('events {} http { server { listen 80; location / { proxy_connect_timeout 1s; proxy_read_timeout 3s; proxy_pass http://'+target+':8900; } } }')
  docker('exec',prefix+'-edge','nginx','-t','-c','/drill/nginx.conf')
  docker('exec',prefix+'-edge','nginx','-s','reload')
 try:
  docker('network','create','--internal',network)
  print(one('''import time,json
from carpool.db import Db
from carpool import offers,orders
from tests.conftest import add_account,make_user
d=Db('/drill/commercial.sqlite3');d.migrate();d.write_now(offers.sync_on)
add_account(d,'synthetic-pool');u=make_user(d)
o=d.write_now(lambda c:orders.create_on(c,u,'plus-3-30d',at=int(time.time())))
d.write_now(lambda c:orders.pay_on(c,o.order_id,'synthetic',o.amount_minor,at=int(time.time())))
d.write_now(lambda c:c.execute("INSERT INTO conversations(conv_id,user_id,account_id,seat,title,mode,created_at,last_seen_at) VALUES ('old-private',?,'synthetic-pool','seat-1','synthetic','writable',?,?)",(u,int(time.time()),int(time.time()))))
d.close();print(json.dumps({'synthetic_source':True}))''').strip(),flush=True)
  env={'CARPOOL_ENV':'local','CARPOOL_ALLOW_MOCK_PAY':'0','CARPOOL_DB':'/drill/commercial.sqlite3','CARPOOL_ORIGIN':'https://commercial.test','CARPOOL_MIRROR_ORIGIN':'https://mirror.test','CARPOOL_ENTRY_KEY':'synthetic-drill-only','PYTHON_DOTENV_DISABLED':'1'}
  commercial=service('commercial',['python','-m','uvicorn','carpool.app:app','--host','0.0.0.0','--port','8900','--no-access-log'],env)
  (root/'nginx.conf').write_text('events {} http { server { listen 80; location / { proxy_connect_timeout 1s; proxy_read_timeout 3s; proxy_pass http://commercial:8900; } } }')
  edge=prefix+'-edge';names.append(edge)
  docker('run','-d','--name',edge,'--network',network,'--cpus','.2','--memory','64m','-v',directory+':/drill:ro',nginx,'nginx','-c','/drill/nginx.conf','-g','daemon off;')
  probe('/login',200)
  # Actual source service stops before T0 snapshot. No production mounts exist.
  docker('stop','-t','5',commercial)
  print(one('''import time,json
from carpool.public_freeze_cli import snapshot_freeze
from carpool.public_pool_transfer import prepare
from carpool.public_environment import initialize
from carpool.db import Db
t0=int(time.time());s=snapshot_freeze('/drill/commercial.sqlite3','/drill/frozen','drill',t0)
p=initialize('/drill/public','https://public.test','https://public-mirror.test');d=Db(p);d.migrate();d.close()
r=prepare('/drill/frozen','/drill/public');print(json.dumps({'freeze':s,'transfer':r}))''').strip(),flush=True)
  public=service('public',['python','-m','uvicorn','carpool.public_web:application','--factory','--host','0.0.0.0','--port','8900','--no-access-log'],{'CARPOOL_PUBLIC_STATE_DIR':'/drill/public','CARPOOL_DB':'/drill/public/public.sqlite3','CARPOOL_ORIGIN':'https://public.test','CARPOOL_MIRROR_ORIGIN':'https://public-mirror.test','CARPOOL_ENTRY_KEY':'synthetic-drill-only','PYTHON_DOTENV_DISABLED':'1'})
  route('public');probe('/capacity',200);probe('/login',404)
  # Public-era data and credential changes must survive a rollback.
  print(one('''import time,json
from carpool.db import Db
from carpool import public_benefit as p,accounts
d=Db('/drill/public/public.sqlite3');now=int(time.time());v=d.write_now(lambda c:p.create_visitor_on(c,now));l=d.write_now(lambda c:p.acquire_on(c,v,'plus',now));d.write_now(lambda c:p.claim_on(c,l.account_id,l.seat,'new-public-chat',l.binding_id,now));d.write_now(lambda c:accounts.put_credentials_on(c,l.account_id,session_token='synthetic-refreshed'));d.write_now(lambda c:p.release_on(c,v,l.lease_id,now));assert d.read_now(lambda c:c.execute('SELECT COUNT(*) FROM conversations').fetchone()[0])==0;d.close();print(json.dumps({'public_write':True,'commercial_history_absent':True}))''').strip(),flush=True)
  # Inject public service loss, then prepare a new commercial copy.
  docker('stop','-t','5',public);probe('/capacity',504)
  print(one('''import time,json
from carpool.public_pool_return import prepare_return
from carpool.db import Db
from carpool.public_freeze import restore_on
r=prepare_return('/drill/frozen','/drill/public','/drill/return')
d=Db('/drill/return/commercial.sqlite3');s=d.write_now(lambda c:restore_on(c,'drill',int(time.time())))
assert d.read_now(lambda c:c.execute('SELECT COUNT(*) FROM conversations WHERE conv_id="old-private"').fetchone()[0])==1
assert d.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_content').fetchone()[0])==0
assert d.read_now(lambda c:c.execute('SELECT MAX(version) FROM account_credentials').fetchone()[0])==2
d.close();p=Db('/drill/public/public.sqlite3');assert p.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_content').fetchone()[0])==1;p.close()
print(json.dumps({'return':r,'synthetic_restore':s,'old_history_preserved':True,'public_history_retained_separately':True}))''').strip(),flush=True)
  env['CARPOOL_DB']='/drill/return/commercial.sqlite3'
  service('returned',['python','-m','uvicorn','carpool.app:app','--host','0.0.0.0','--port','8900','--no-access-log'],env)
  route('returned');probe('/login',200);probe('/capacity',404)
  print(json.dumps({'actual_nginx_switch':True,'actual_service_failure_504':True,'rollback_commercial_login_200':True,'production_touched':False,'upstream_calls':0}),flush=True)
 finally:
  for name in reversed(names):subprocess.run(['docker','rm','-f',name],capture_output=True,timeout=20)
  subprocess.run(['docker','network','rm',network],capture_output=True,timeout=20)
  print(json.dumps({'cleanup_containers':all(subprocess.run(['docker','inspect',n],capture_output=True).returncode!=0 for n in names)}),flush=True)
