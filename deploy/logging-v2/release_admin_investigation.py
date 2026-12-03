"""Apply exact investigation images; preserve existing connectors and state."""
import argparse
import copy
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path

import release_swap as swap

MOUNT = '/opt/chatshare-admin-case:/run/chatshare-admin-case:ro'
PUBLIC = 'chatshare-public-production-site-1'
COMMERCIAL = 'commercial-production-site'


def env_of(container):
    return dict(value.split('=',1) for value in container['Config']['Env'])


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('mode',choices=('apply','rollback'))
    cli.add_argument('commercial_sha')
    cli.add_argument('public_sha')
    options=cli.parse_args()
    shas=[options.public_sha,options.commercial_sha]
    if os.geteuid()!=0 or not all(re.fullmatch('[0-9a-f]{40}',s) for s in shas):
        cli.error('root and exact revisions required')
    os.umask(0o077)
    tag='investigation-'+shas[1][:8]
    root=Path('/opt/chatshare-investigation')/tag
    d=swap.Docker()
    targets=[
        (PUBLIC,'chatshare-public-site',shas[0],8900,'/'),
        (COMMERCIAL,'chatshare-site',shas[1],8920,'/healthz'),
    ]

    def healthy(name,port,path):
        for _ in range(6):
            if d.probe(name,dict(port=port,path=path,statuses=[200])):
                return
            time.sleep(1)
        raise RuntimeError('unhealthy:'+name)

    def restore(name,port,path,prior):
        backup=name+'-before-'+tag
        failed=name+'-failed-'+tag
        assert d.container(backup)['Id']==prior and not d.container(failed)
        if d.container(name):
            d.stop(name,15)
            d.rename(name,failed)
        d.rename(backup,name)
        d.start(name)
        healthy(name,port,path)
        print('restored',name,flush=True)

    if options.mode=='rollback':
        result=json.loads((root/'result.json').read_text())
        for name,_,_,_,_ in targets:
            assert d.container(name)['Id']==result[name]['new']
            assert d.container(name+'-before-'+tag)['Id']==result[name]['old']
        for name,_,_,port,path in reversed(targets):
            restore(name,port,path,result[name]['old'])
        return

    old={name:d.container(name) for name,_,_,_,_ in targets}
    assert all(v and v['State']['Running'] for v in old.values())
    assert 'unified-admin-production' in set(old[PUBLIC]['NetworkSettings']['Networks']) & set(old[COMMERCIAL]['NetworkSettings']['Networks'])
    public_env,commercial_env=map(env_of,(old[PUBLIC],old[COMMERCIAL]))
    assert not public_env.get('CHATSHARE_MANAGEMENT_KEY')
    assert 'CHATSHARE_MANAGEMENT_READ_KEY' not in public_env and 'CHATSHARE_MANAGEMENT_PUBLIC_READ_KEY' not in commercial_env
    assert public_env.get('CHATSHARE_ACCOUNT_HEALTH_PROBE_KEY') and hmac.compare_digest(
        public_env['CHATSHARE_ACCOUNT_HEALTH_PROBE_KEY'],commercial_env['CHATSHARE_MANAGEMENT_PUBLIC_KEY'])
    assert commercial_env['CHATSHARE_MANAGEMENT_PUBLIC_URL']=='http://'+PUBLIC+':8900'
    assert Path('/opt/chatshare-admin-case/reader.sock').is_socket()
    for db in (
        '/home/ubuntu/chatshare-public-benefit/production/site-state/public.sqlite3',
        '/opt/chatshare-commercial-production/state/mirror.sqlite3',
    ):
        with sqlite3.connect('file:'+db+'?mode=ro',uri=True) as connection:
            if connection.execute("SELECT 1 FROM pb_tasks WHERE state='running' LIMIT 1").fetchone():
                raise SystemExit('existing tasks; wait for a quiet window')
    for name,repo,sha,port,path in targets:
        img=d.image(repo+':investigation-'+sha)
        assert img and img['Config']['Labels'][swap.REVISION]==sha
        assert not d.container(name+'-before-'+tag) and not d.container(name+'-failed-'+tag)
        healthy(name,port,path)
    root.mkdir()
    (root/'before.json').write_text(json.dumps({n:swap.normalize(v) for n,v in old.items()}))
    key=secrets.token_urlsafe(48)
    renamed=[]
    result={}
    try:
        for name,repo,sha,port,path in targets:
            before=old[name]
            assert d.container(name)['Id']==before['Id']
            cfg={k:copy.deepcopy(before['Config'][k]) for k in swap.CONFIG_KEYS if k in before['Config']}
            cfg['Image']=repo+':investigation-'+sha
            image=d.image(cfg['Image'])
            labels=image['Config']['Labels']
            cfg['Labels']={**(cfg.get('Labels') or {}),**labels}
            cfg['HostConfig']=copy.deepcopy(before['HostConfig'])
            cfg['NetworkingConfig']={'EndpointsConfig':{n:{'Aliases':[a for a in (v.get('Aliases') or [])
                if a not in (before['Id'],before['Id'][:12])]} for n,v in before['NetworkSettings']['Networks'].items()}}
            field='CHATSHARE_MANAGEMENT_READ_KEY' if name==PUBLIC else 'CHATSHARE_MANAGEMENT_PUBLIC_READ_KEY'
            cfg['Env'].append(field+'='+key)
            expected=swap.normalize(before)
            expected['Config']['Env'].append(swap._hash_env(field+'='+key))
            if name==COMMERCIAL:
                cfg['HostConfig']['Binds']=(cfg['HostConfig'].get('Binds') or [])+[MOUNT]
                expected['HostConfig']['Binds']=cfg['HostConfig']['Binds']
                expected['Mounts'].append(dict(Type='bind',Source='/opt/chatshare-admin-case',
                    Destination='/run/chatshare-admin-case',Mode='ro',RW=False,Propagation='rprivate'))
                expected['Mounts'].sort(key=lambda m:(m['Destination'],m['Source']))
            d.stop(name,20)
            try:
                d.rename(name,name+'-before-'+tag)
            except BaseException:
                d.start(name)
                raise
            renamed.append((name,port,path,before['Id']))
            d.create(name,cfg)
            d.start(name)
            healthy(name,port,path)
            current=d.container(name)
            assert current['Image']==image['Id'] and not current['RestartCount']
            assert not swap.identity_diff(swap.normalize(current),expected,labels)
            result[name]={'old':before['Id'],'new':current['Id'],'revision':sha}
            print('swapped',name,sha,flush=True)
        (root/'result.json').write_text(json.dumps(result))
    except BaseException:
        for args in reversed(renamed):
            restore(*args)
        raise


if __name__=='__main__':
    main()
