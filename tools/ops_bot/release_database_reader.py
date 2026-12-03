"""Deploy only the internal database reader and its bot tools; retain rollback."""
import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import yaml
from database_reader import DATABASES
from refresh_query_prompts import refresh, restore
from release_query import replace, swap

BASE=Path('/opt/hermes-ops')
UNIT=Path('/etc/systemd/system/chatshare-ops-database-reader.service')


def systemctl(*args):subprocess.run(['systemctl',*args],capture_output=True,check=True)


def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=['apply','rollback']);p.add_argument('sha');a=p.parse_args()
    assert os.geteuid()==0 and re.fullmatch('[a-f0-9]{40}',a.sha)
    os.umask(0o077)
    release=Path('/opt/chatshare-ops-query/releases')/a.sha
    source=release/'source/tools/ops_bot'
    assert Path(__file__).resolve()==source/'release_database_reader.py'
    evidence=release/'deployment';d=swap.Docker();name='hermes-ops'
    previous=name+'-before-db-'+a.sha[:12];failed=name+'-failed-db-'+a.sha[:12]
    files=[BASE/'data/config.yaml',BASE/'data/SOUL.md',BASE/'compose.yaml']
    def restore_files():
        for i,f in enumerate(files):replace(f,(evidence/f'{i}.before').read_bytes(),**json.loads((evidence/f'{i}.stat').read_text()))
    if a.action=='rollback':
        r=json.loads((evidence/'result.json').read_text());assert d.container(name)['Id']==r['new']
        d.stop(name,30);d.rename(name,failed);systemctl('disable','--now',UNIT.name)
        restore_files();restore(BASE/'data/state.db',evidence/'prompts.private.json')
        d.rename(previous,name);d.start(name);assert d.container(name)['State']['Running']
        print('database_reader_rollback_running');return
    assert not evidence.exists() and not UNIT.exists() and not d.container(previous)
    old=d.container(name);assert old['State']['Running']
    config=yaml.safe_load(files[0].read_text())
    assert config['platforms']['qqbot']['extra']['group_policy']=='allowlist'
    assert config['platforms']['qqbot']['extra']['dm_policy']=='disabled'
    assert config['platform_toolsets']['qqbot']==['clarify','mcp-ops']
    evidence.mkdir(mode=0o700)
    for i,f in enumerate(files):
        st=f.stat();(evidence/f'{i}.before').write_bytes(f.read_bytes())
        (evidence/f'{i}.stat').write_text(json.dumps(dict(uid=st.st_uid,gid=st.st_gid,mode=st.st_mode&0o777)))
    (evidence/'before.json').write_text(json.dumps(swap.normalize(old)))
    target=BASE/'mcp'/('query-'+a.sha);target.mkdir(mode=0o755);target.chmod(0o755)
    for filename in ('query_mcp.py','database_reader.py','QUERY_SOUL.md'):
        shutil.copyfile(source/filename,target/filename);(target/filename).chmod(0o644)
    broker=BASE/'query-broker';broker.mkdir(exist_ok=True);os.chown(broker,0,10000);broker.chmod(0o750)
    config['mcp_servers']['ops']['args']=['/opt/mcp/query-'+a.sha+'/query_mcp.py']
    config['mcp_servers']['ops']['timeout']=90
    cfg={k:copy.deepcopy(old['Config'][k]) for k in swap.CONFIG_KEYS if k in old['Config']}
    cfg['Labels']={**(cfg.get('Labels') or {}),'chatshare.ops-query.revision':a.sha}
    cfg['HostConfig']=copy.deepcopy(old['HostConfig']);bind=str(broker)+':/opt/query-broker:ro'
    assert not any(m['Destination']=='/opt/query-broker' for m in old['Mounts'])
    cfg['HostConfig']['Binds'].append(bind)
    cfg['NetworkingConfig']={'EndpointsConfig':{n:{'Aliases':[x for x in v.get('Aliases') or [] if x not in (old['Id'],old['Id'][:12])]} for n,v in old['NetworkSettings']['Networks'].items()}}
    compose=yaml.safe_load(files[2].read_text());service=next(v for v in compose['services'].values() if v.get('container_name')==name)
    service['volumes'].append(bind);service['labels']={**service.get('labels',{}),'chatshare.ops-query.revision':a.sha}
    expected=swap.normalize(old);expected['HostConfig']['Binds']=cfg['HostConfig']['Binds']
    expected['Mounts'].append(dict(Type='bind',Source=str(broker),Destination='/opt/query-broker',Mode='ro',RW=False,Propagation='rprivate'))
    expected['Mounts'].sort(key=lambda m:(m['Destination'],m['Source']))
    renamed=False
    try:
        # mode=ro protects DB contents, but WAL readers may need to create/update
        # coordination sidecars. Do not bind-mount individual DB/shm inodes.
        coordination_dirs=sorted({str(Path(p).parent) for p in DATABASES.values()})
        UNIT.write_text('[Unit]\nDescription=ChatShare bounded read-only database queries\nAfter=local-fs.target\n[Service]\nType=simple\nExecStart=/usr/bin/python3 '+str(target/'database_reader.py')+'\nRestart=on-failure\nRestartSec=3\nNoNewPrivileges=true\nProtectSystem=strict\nProtectHome=read-only\nPrivateTmp=true\nRestrictAddressFamilies=AF_UNIX\nReadWritePaths='+str(broker)+' '+' '.join(coordination_dirs)+'\nMemoryMax=512M\nTasksMax=16\n[Install]\nWantedBy=multi-user.target\n')
        UNIT.chmod(0o644);systemctl('daemon-reload');systemctl('enable','--now',UNIT.name)
        time.sleep(1);assert (broker/'reader.sock').exists()
        d.stop(name,30);d.rename(name,previous);renamed=True
        replace(files[0],yaml.safe_dump(config,allow_unicode=True).encode())
        replace(files[1],(source/'QUERY_SOUL.md').read_bytes())
        replace(files[2],yaml.safe_dump(compose,allow_unicode=True).encode(),uid=0,gid=0,mode=0o644)
        count=refresh(BASE/'data/state.db',evidence/'prompts.private.json')
        d.create(name,cfg);d.start(name);time.sleep(3)
        current=d.container(name)
        assert current['State']['Running'] and current['RestartCount']==0
        assert not swap.identity_diff(swap.normalize(current),expected,{'chatshare.ops-query.revision':a.sha})
        (evidence/'result.json').write_text(json.dumps(dict(old=old['Id'],new=current['Id'],revision=a.sha,prompts_refreshed=count)))
        print(json.dumps(dict(running=True,revision=a.sha,prompts_refreshed=count,rollback=previous)))
    except BaseException:
        subprocess.run(['systemctl','disable','--now',UNIT.name],capture_output=True)
        if renamed:
            if d.container(name):d.stop(name,30);d.rename(name,failed)
            restore_files()
            if (evidence/'prompts.private.json').exists():restore(BASE/'data/state.db',evidence/'prompts.private.json')
            d.rename(previous,name);d.start(name)
        raise


if __name__=='__main__':main()
