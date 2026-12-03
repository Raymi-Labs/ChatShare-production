"""Exact site-only swap on OVH; leave the existing business database in place."""
import argparse
import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import time

BASE = 'chatshare-site:renewal-69f4ee779cb88a32adb8d3d3d8086b805e6911c9'
ROOT = Path('/opt/chatshare-ops-digest')
PROD_REPORTS = Path('/opt/chatshare-bot/daily-reports')
TARGET = '/ops-report-data'
ENV = 'CHATSHARE_OPS_REPORT_DIR='+TARGET
PROBE = {'port': 8920, 'path': '/healthz', 'statuses': [200]}
spec = importlib.util.spec_from_file_location('swap', Path(__file__).resolve().parents[2]/'deploy/logging-v2/release_swap.py')
swap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(swap)


def healthy(docker, name):
    for _ in range(35):
        if docker.probe(name, PROBE):
            return
        time.sleep(1)
    raise RuntimeError('site_health_failed')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('apply','rollback'))
    parser.add_argument('stage', choices=('acceptance','production'))
    parser.add_argument('sha')
    args = parser.parse_args()
    if os.geteuid() != 0 or not re.fullmatch('[0-9a-f]{40}',args.sha):
        parser.error('root and exact release SHA required')
    os.umask(0o077)
    name = 'commercial-'+args.stage+'-site'
    tag = 'ops-report-'+args.sha
    before = name+'-before-'+tag[:20]
    failed = name+'-failed-'+tag[:20]
    release = ROOT/args.sha
    record = release/(args.stage+'.json')
    data = PROD_REPORTS if args.stage == 'production' else release/'acceptance-reports'
    bind = str(data)+':'+TARGET+':ro'
    d = swap.Docker()
    old = d.container(name)
    if args.action == 'rollback':
        marker = json.loads(record.read_text())
        previous = d.container(before)
        if not old or old['Id'] != marker['new'] or not previous or previous['Id'] != marker['old'] or d.container(failed):
            raise RuntimeError('rollback_identity_changed')
        d.stop(name,30)
        d.rename(name,failed)
        d.rename(before,name)
        d.start(name)
        healthy(d,name)
        print('rollback_verified', args.stage, marker['old'][:12])
        return
    if (not old or not old['State']['Running'] or old['Config']['Image'] != BASE
            or d.container(before) or d.container(failed) or record.exists()):
        raise RuntimeError('site_identity_changed')
    st = data.stat()
    if not data.is_dir() or data.is_symlink() or st.st_uid != 0 or st.st_gid != 10001 or st.st_mode & 0o7777 != 0o2750:
        raise RuntimeError('unsafe_report_mount')
    img = 'chatshare-site:'+tag
    im = d.image(img)
    if not im or im['Config']['Labels'][swap.REVISION] != args.sha:
        raise RuntimeError('image_revision_mismatch')
    if any(v.startswith('CHATSHARE_OPS_REPORT_DIR=') for v in old['Config']['Env']):
        raise RuntimeError('unexpected_existing_report_config')
    config = {k:copy.deepcopy(old['Config'][k]) for k in swap.CONFIG_KEYS if k in old['Config']}
    config['Image'] = img
    config['Env'].append(ENV)
    config['Labels'] = {**(config.get('Labels') or {}), **im['Config']['Labels']}
    config['HostConfig'] = copy.deepcopy(old['HostConfig'])
    config['HostConfig']['Binds'] = (config['HostConfig']['Binds'] or [])+[bind]
    config['NetworkingConfig'] = {'EndpointsConfig':{n:{'Aliases':[a for a in v.get('Aliases') or []
        if a not in (old['Id'],old['Id'][:12])]} for n,v in old['NetworkSettings']['Networks'].items()}}
    original = swap.normalize(old)
    original['Config']['Env'].append(swap._hash_env(ENV))
    original['HostConfig']['Binds'] = (original['HostConfig']['Binds'] or [])+[bind]
    original['Mounts'].append(dict(Type='bind', Source=str(data), Destination=TARGET, Mode='ro', RW=False, Propagation='rprivate'))
    original['Mounts'].sort(key=lambda m:(m['Destination'],m['Source']))
    d.stop(name,30)
    renamed = False
    try:
        d.rename(name,before)
        renamed = True
        d.create(name,config)
        d.start(name)
        healthy(d,name)
        new = d.container(name)
        diff = swap.identity_diff(swap.normalize(new),original,im['Config']['Labels'])
        if diff or new['Image'] != im['Id'] or new['RestartCount'] != 0:
            raise RuntimeError('site_config_mismatch:'+','.join(diff))
        record.write_text(json.dumps(dict(old=old['Id'], new=new['Id'], image=im['Id'], rollback=before)))
        print(json.dumps(dict(stage=args.stage, revision=args.sha, image=im['Id'], rollback=before)))
    except BaseException:
        if renamed:
            if d.container(name):
                d.stop(name,30)
                d.rename(name,failed)
            d.rename(before,name)
        d.start(name)
        healthy(d,name)
        raise


if __name__ == '__main__':
    main()
