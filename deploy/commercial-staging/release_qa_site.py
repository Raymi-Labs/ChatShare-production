"""Reversible staging site swap. Never targets a production container."""
import argparse
import copy
import importlib.util
import json
import os
import re
import time
from pathlib import Path

name = 'commercial-acceptance-site'
origin = 'https://site.acceptance.chat.chatshare.tv'
target = '/run/chatshare-qa'
mount = {target:'rw,nosuid,nodev,noexec,size=65536,mode=0700,uid=10001,gid=10001'}
probe = {'port':8920,'path':'/healthz','statuses':[200]}
spec = importlib.util.spec_from_file_location('release_swap',
    Path(__file__).resolve().parents[1]/'logging-v2/release_swap.py')
swap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(swap)


def healthy(d):
    for _ in range(20):
        if d.probe(name,probe):
            return
        time.sleep(1)
    raise RuntimeError('acceptance_site_unhealthy')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=('apply','rollback'))
    parser.add_argument('sha')
    parser.add_argument('--subject')
    args=parser.parse_args()
    if os.geteuid()!=0 or not re.fullmatch('[0-9a-f]{40}',args.sha):
        parser.error('root and exact revision required')
    release=Path('/opt/chatshare-qa-bridge/releases')/args.sha
    if not Path(__file__).resolve().is_relative_to(release):
        parser.error('run from release directory')
    os.umask(0o077)
    before=name+'-before-qa-'+args.sha[:12]
    failed=name+'-failed-qa-'+args.sha[:12]
    record=release/'deployment.json'
    d=swap.Docker()
    old=d.container(name)
    if args.action=='rollback':
        state=json.loads(record.read_text())
        previous=d.container(before)
        if not old or old['Id']!=state['new'] or not previous or previous['Id']!=state['old'] or d.container(failed):
            raise RuntimeError('rollback_identity_changed')
        d.stop(name,20)
        d.rename(name,failed)
        d.rename(before,name)
        d.start(name)
        healthy(d)
        print('acceptance_rollback_verified')
        return
    if not re.fullmatch('[A-Za-z0-9_-]{1,80}', args.subject or ''):
        parser.error('one acceptance user id is required')
    if not old or not old['State']['Running'] or record.exists() or d.container(before) or d.container(failed):
        raise RuntimeError('acceptance_site_identity_changed')
    state=[x['Source'] for x in old['Mounts'] if x['Destination']=='/state']
    if (len(state)!=1 or not re.fullmatch('/opt/chatshare-commercial-staging/[0-9a-f]{40}/business-state',state[0])
            or 'CHATSHARE_BASE_URL='+origin not in old['Config']['Env']
            or any(x.startswith('CHATSHARE_QA_SEAT_') for x in old['Config']['Env'])
            or target in (old['HostConfig'].get('Tmpfs') or {})):
        raise RuntimeError('unexpected_acceptance_configuration')
    ref='chatshare-site:acceptance-qa-'+args.sha
    image=d.image(ref)
    labels=(image or {}).get('Config',{}).get('Labels',{})
    if labels.get(swap.REVISION)!=args.sha:
        raise RuntimeError('image_revision_mismatch')
    extra=['CHATSHARE_QA_SEAT_OFFER_FILE='+target+'/offer.json','CHATSHARE_QA_SEAT_SUBJECT='+args.subject]
    config={k:copy.deepcopy(old['Config'][k]) for k in swap.CONFIG_KEYS if k in old['Config']}
    config['Image']=image['Id']
    config['Labels']={**(config['Labels'] or {}),**labels}
    config['Env']+=extra
    config['HostConfig']=copy.deepcopy(old['HostConfig'])
    tmpfs={**(config['HostConfig'].get('Tmpfs') or {}),**mount}
    config['HostConfig']['Tmpfs']=tmpfs
    config['NetworkingConfig']={'EndpointsConfig':{network:{
        'Aliases':[a for a in (item.get('Aliases') or []) if a not in (old['Id'],old['Id'][:12])]
        } for network,item in old['NetworkSettings']['Networks'].items()}}
    expected=swap.normalize(old)
    expected['Config']['Env']+=[swap._hash_env(e) for e in extra]
    expected['HostConfig']['Tmpfs']=tmpfs
    d.stop(name,20)
    renamed=False
    try:
        d.rename(name,before)
        renamed=True
        d.create(name,config)
        d.start(name)
        healthy(d)
        new=d.container(name)
        normalized=swap.normalize(new)
        normalized['Mounts']=[m for m in normalized['Mounts'] if m['Destination']!=target or m['Type']!='tmpfs']
        if (new['Image']!=image['Id'] or new['RestartCount']
                or swap.identity_diff(normalized,expected,labels)):
            raise RuntimeError('unexpected_acceptance_candidate_configuration')
        record.write_text(json.dumps(dict(old=old['Id'],new=new['Id'])))
        print('acceptance_running',args.sha)
    except BaseException:
        if renamed:
            if d.container(name):
                d.stop(name,20)
                d.rename(name,failed)
            d.rename(before,name)
        d.start(name)
        healthy(d)
        raise


if __name__=='__main__':
    main()
