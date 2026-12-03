"""Promote tested immutable images; never copy candidate accounts or databases."""
import json
import secrets
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

base=Path('/home/ubuntu/chatshare-public-benefit');root=base/'production';sha=(base/'slots-sha').read_text().strip();tag='v3.3.0'
assert sha=='d8630962b81148a67384e78bfece5087405f6979','unexpected v3.3.0 source'
source=base/'builds'/sha;backup=root/'releases'/tag
assert not backup.exists(),'release already prepared'
# Keep unfinished task records; graceful mirror shutdown drains connected HTTP requests.
c=sqlite3.connect(root/'site-state/public.sqlite3')
unfinished_before=c.execute("SELECT count(*) FROM pb_tasks WHERE state='running'").fetchone()[0]
assert not c.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone(),'active jobs'
assert not c.execute("SELECT 1 FROM chrome_imports WHERE state NOT IN ('committed','failed','expired','cancelled')").fetchone(),'active import'
images={};prior={}
for n in ['site','mirror','worker']:
 info=json.loads(subprocess.check_output(['docker','image','inspect','chatshare-public-'+n+':'+sha]))[0]
 assert info['Config']['Labels']['org.opencontainers.image.revision']==sha
 assert int(info['Config']['Labels']['chatshare.schema_max'])>=28
 images[n]=info['Id']
 current=json.loads(subprocess.check_output(['docker','inspect','chatshare-public-production-'+n+'-1']))[0]
 prior[n]={'image':current['Image'],'revision':current['Config']['Labels'].get('org.opencontainers.image.revision')}
backup.mkdir(parents=True,mode=0o700)
for name in ['.env','compose.yml','compose.cutover.yml']:
 shutil.copyfile(root/name,backup/name);(backup/name).chmod(0o600)
shutil.copytree(root/'private',backup/'private')
(backup/'prior-images.json').write_text(json.dumps(prior))
# Stop only the existing scheduler; preserve the shared lock and its ownership.
subprocess.run(['docker','stop','-t','45','chatshare-public-production-worker-1'],check=True,stdout=subprocess.DEVNULL)
# SIGTERM starts a bounded drain; persistent long-lived connections may need
# timeout termination. No parallel mirror/recovery process or task-status rewrite.
subprocess.run(['docker','kill','--signal=SIGTERM','chatshare-public-production-mirror-1'],check=True,stdout=subprocess.DEVNULL)
for _attempt in range(12):
 old=json.loads(subprocess.check_output(['docker','inspect','chatshare-public-production-mirror-1']))[0]
 if not old['State']['Running']:break
 time.sleep(5)
else:
 subprocess.run(['docker','stop','-t','10','chatshare-public-production-mirror-1'],check=True,stdout=subprocess.DEVNULL)
 old=json.loads(subprocess.check_output(['docker','inspect','chatshare-public-production-mirror-1']))[0]
print(json.dumps({'old_mirror_exit':old['State']['ExitCode'],'unfinished_task_records_preserved':unfinished_before}),flush=True)
assert not old['State']['Running'],'old mirror must stop before a replacement'

b=sqlite3.connect(backup/'public-before.sqlite3');c.backup(b);assert b.execute('PRAGMA integrity_check').fetchone()[0]=='ok';b.close();c.close();(backup/'public-before.sqlite3').chmod(0o600)
runtime=Path('/opt/chatshare-linux-chrome/releases')/tag/'runtime';runtime.mkdir(parents=True,exist_ok=False)
for n in ['service.py','capture.py','session_import.py','proxy_bridge.py','controller.py','requirements.txt']:shutil.copyfile(source/'deploy/linux-chrome'/n,runtime/n)
shutil.copyfile(source/'carpool/deploy/chatshare-slot-worker/host_relay.py',runtime/'host_relay.py');(runtime/'REVISION').write_text(sha+'\n')
state=root/'slot-controller';state.mkdir(mode=0o700,exist_ok=False)
key=secrets.token_urlsafe(40)
cfg={'api_key':key,'state_dir':str(state),'runtime_dir':str(runtime),
 'python':'/opt/chatshare-linux-chrome/releases/v3.0.3-beta.4/.venv/bin/python','bridge_host':'172.28.0.1','port':8898,
 'routes_file':str(root/'private/chrome-pool.json'),'ports_file':str(state/'ports.json'),
 'existing_slots':['vm-plus-pool-'+str(i) for i in range(1,5)]+['vm-pro-dual'],
 'trusted_relay_hosts':['172.20.0.1','127.0.0.1'],'trusted_relay_ports':[11180],'relay_port_map':{'11180':11080},
 'template':json.loads(Path('/etc/chatshare-linux-chrome/vm-plus-pool-4.json').read_text())}
(state/'config.json').write_text(json.dumps(cfg));(state/'config.json').chmod(0o600)
(state/'ports.json').write_text(json.dumps([8787,8793,8794,8795,8796,8797]));(state/'ports.json').chmod(0o600)
worker=root/'private/worker.json';data=json.loads(worker.read_text());data['slot_controller']={'base_url':'http://172.28.0.1:8898','bridge_host':'172.28.0.1','api_key':key};worker.write_text(json.dumps(data));worker.chmod(0o600)
for name,command in [('controller',cfg['python']+' '+str(runtime/'controller.py')+' --config '+str(state/'config.json')),('relay','/usr/bin/python3 '+str(runtime/'host_relay.py')+' --bind 172.28.0.1 --subnet 172.28.0.0/16 --ports-file '+str(state/'ports.json')+' --apply')]:
 unit=Path('/etc/systemd/system/chatshare-public-slot-'+name+'.service');assert not unit.exists()
 unit.write_text('[Unit]\nDescription=ChatShare private slot '+name+'\nAfter=docker.service\n[Service]\nExecStart='+command+'\nUMask=0077\nRestart=on-failure\nStandardOutput=null\nStandardError=null\n[Install]\nWantedBy=multi-user.target\n')
subprocess.run(['systemctl','daemon-reload'],check=True)
for name in ['controller','relay']:subprocess.run(['systemctl','enable','--now','chatshare-public-slot-'+name],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
# Existing five runtimes and their overrides remain byte-for-byte unchanged.
for n in images:subprocess.run(['docker','tag','chatshare-public-'+n+':'+sha,'chatshare-public-'+n+':'+tag],check=True)
p=root/'.env';p.write_text('\n'.join('PUBLIC_REVISION='+tag if x.startswith('PUBLIC_REVISION=') else x for x in p.read_text().splitlines())+'\n');p.chmod(0o600)
with (backup/'deploy.log').open('w') as log:subprocess.run(['docker','compose','-f','compose.yml','-f','compose.cutover.yml','--profile','cutover','up','-d','site','mirror','worker'],cwd=root,stdout=log,stderr=log,check=True)
print(json.dumps({'tag':tag,'sha':sha,'images':images,'backup':str(backup),'existing_runtimes_restarted':False}))
