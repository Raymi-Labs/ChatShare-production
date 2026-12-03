"""Root-only deployment of the internal bot query tools, with exact rollback."""
import argparse
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile
import time
import yaml

BASE=Path('/opt/hermes-ops')
IMAGE='sha256:d4da4a40cd7a28aba983775d9fd31d94cbf153eeb0cb9e844d6d0f612b7c24db'
REMOVED={'/data/business','/data/mirror','/data/public'}
spec=importlib.util.spec_from_file_location('swap',Path(__file__).resolve().parents[2]/'deploy/logging-v2/release_swap.py')
swap=importlib.util.module_from_spec(spec);spec.loader.exec_module(swap)


def replace(path,raw,uid=10000,gid=10000,mode=0o640):
    with NamedTemporaryFile(dir=path.parent,delete=False) as f:
        tmp=Path(f.name)
        try:
            os.fchown(f.fileno(),uid,gid);os.fchmod(f.fileno(),mode)
            f.write(raw);f.flush();os.fsync(f.fileno())
            os.replace(tmp,path)
        finally:tmp.unlink(missing_ok=True)


def unit(command):
    subprocess.run(['systemctl',*command],check=True,capture_output=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=('apply','rollback'))
    parser.add_argument('sha')
    a=parser.parse_args()
    assert os.geteuid()==0 and re.fullmatch('[0-9a-f]{40}',a.sha)
    os.umask(0o077)
    release=Path('/opt/chatshare-ops-query/releases')/a.sha
    source=release/'source/tools/ops_bot'
    assert Path(__file__).resolve()==source/'release_query.py'
    evidence=release/'deployment'
    name='hermes-ops';previous=name+'-before-query-'+a.sha[:12];failed=name+'-failed-query-'+a.sha[:12]
    d=swap.Docker()
    files=[BASE/'data/config.yaml',BASE/'data/SOUL.md',BASE/'compose.yaml']
    service=Path('/etc/systemd/system/chatshare-ops-query-snapshot.service')
    timer=Path('/etc/systemd/system/chatshare-ops-query-snapshot.timer')
    if a.action=='rollback':
        marker=json.loads((evidence/'result.json').read_text())
        assert d.container(name)['Id']==marker['new'] and d.container(previous)['Id']==marker['old']
        unit(['disable','--now',timer.name])
        d.stop(name,30);d.rename(name,failed)
        for i,path in enumerate(files):
            st=json.loads((evidence/f'{i}.stat.json').read_text())
            replace(path,(evidence/f'{i}.before').read_bytes(),**st)
        d.rename(previous,name);d.start(name)
        assert d.container(name)['State']['Running']
        print('query_rollback_running')
        return
    old=d.container(name)
    assert old['Image']==IMAGE and old['State']['Running'] and not d.container(previous) and not d.container(failed)
    assert not evidence.exists() and not service.exists() and not timer.exists()
    config=yaml.safe_load(files[0].read_text())
    assert config['platform_toolsets']['qqbot']==['clarify','mcp-ops']
    assert config['platforms']['qqbot']['extra']['dm_policy']=='disabled'
    assert config['platforms']['qqbot']['extra']['group_policy']=='allowlist'
    assert len(config['platforms']['qqbot']['extra']['group_allow_from'])==1
    private=BASE/'query-private'
    reader=private/'reader.token'
    assert reader.is_file() and not reader.is_symlink() and reader.stat().st_mode & 0o077==0
    assert not (private/'admin.json').exists(), 'separate the previous admin secret before installing'
    evidence.mkdir(mode=0o700)
    for i,path in enumerate(files):
        st=path.stat()
        (evidence/f'{i}.before').write_bytes(path.read_bytes())
        (evidence/f'{i}.stat.json').write_text(json.dumps(dict(uid=st.st_uid,gid=st.st_gid,mode=st.st_mode & 0o777)))
    (evidence/'before.json').write_text(json.dumps(swap.normalize(old)))
    tools=BASE/'mcp'/('query-'+a.sha)
    tools.mkdir(mode=0o755)
    # Root's restrictive umask must not hide non-secret source from the MCP UID.
    tools.chmod(0o755)
    for file in ('query_mcp.py','query_snapshots.py','collect_services.py','QUERY_SOUL.md'):
        shutil.copyfile(source/file,tools/file);(tools/file).chmod(0o644)
    config['mcp_servers']['ops']['args']=['/opt/mcp/query-'+a.sha+'/query_mcp.py']
    config['mcp_servers']['ops']['timeout']=90
    cfg={k:copy.deepcopy(old['Config'][k]) for k in swap.CONFIG_KEYS if k in old['Config']}
    cfg['Labels']={**(cfg.get('Labels') or {}),'chatshare.ops-query.revision':a.sha}
    cfg['HostConfig']=copy.deepcopy(old['HostConfig'])
    binds=cfg['HostConfig']['Binds']
    assert {b.split(':')[1] for b in binds if b.split(':')[1] in REMOVED}==REMOVED
    bind=str(private)+':/opt/query-private:ro'
    cfg['HostConfig']['Binds']=[b for b in binds if b.split(':')[1] not in REMOVED]+[bind]
    cfg['NetworkingConfig']={'EndpointsConfig':{n:{'Aliases':[x for x in v.get('Aliases') or [] if x not in (old['Id'],old['Id'][:12])]} for n,v in old['NetworkSettings']['Networks'].items()}}
    compose=yaml.safe_load(files[2].read_text())
    services=compose['services']
    key=next(k for k,v in services.items() if v.get('container_name')==name)
    volumes=services[key]['volumes']
    assert all(isinstance(v,str) for v in volumes)
    services[key]['volumes']=[v for v in volumes if v.split(':')[1] not in REMOVED]+[bind]
    services[key]['labels']={**services[key].get('labels',{}),'chatshare.ops-query.revision':a.sha}
    expected=swap.normalize(old)
    expected['HostConfig']['Binds']=cfg['HostConfig']['Binds']
    expected['Mounts']=[m for m in expected['Mounts'] if m['Destination'] not in REMOVED]
    expected['Mounts'].append(dict(Type='bind',Source=str(private),Destination='/opt/query-private',Mode='ro',RW=False,Propagation='rprivate'))
    expected['Mounts'].sort(key=lambda m:(m['Destination'],m['Source']))
    d.stop(name,30)
    renamed=False
    try:
        d.rename(name,previous);renamed=True
        replace(files[0],yaml.safe_dump(config,allow_unicode=True).encode())
        replace(files[1],(source/'QUERY_SOUL.md').read_bytes())
        replace(files[2],yaml.safe_dump(compose,allow_unicode=True).encode(),uid=0,gid=0,mode=0o644)
        d.create(name,cfg);d.start(name)
        time.sleep(3)
        current=d.container(name)
        assert current['State']['Running'] and current['RestartCount']==0
        assert not swap.identity_diff(swap.normalize(current),expected,{'chatshare.ops-query.revision':a.sha})
        service.write_text('[Unit]\nDescription=ChatShare read-only query snapshots\nAfter=docker.service\n[Service]\nType=oneshot\nUMask=0022\nExecStart=/usr/bin/python3 '+str(tools/'collect_services.py')+'\nTimeoutStartSec=90\n')
        timer.write_text('[Unit]\nDescription=Refresh ChatShare read-only observations each minute\n[Timer]\nOnBootSec=30s\nOnUnitInactiveSec=60s\n[Install]\nWantedBy=timers.target\n')
        service.chmod(0o644);timer.chmod(0o644)
        unit(['daemon-reload']);unit(['start',service.name]);unit(['enable','--now',timer.name])
        (evidence/'result.json').write_text(json.dumps(dict(old=old['Id'],new=current['Id'],revision=a.sha)))
        print(json.dumps(dict(state='running',revision=a.sha,database_mounts_removed=sorted(REMOVED),rollback=previous)))
    except BaseException:
        if timer.exists():
            subprocess.run(['systemctl','disable','--now',timer.name],capture_output=True)
        if renamed:
            if d.container(name):d.stop(name,30);d.rename(name,failed)
            for i,path in enumerate(files):
                st=json.loads((evidence/f'{i}.stat.json').read_text());replace(path,(evidence/f'{i}.before').read_bytes(),**st)
            d.rename(previous,name)
        d.start(name)
        raise


if __name__=='__main__':main()
