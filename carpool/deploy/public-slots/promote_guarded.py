"""Release a tested immutable source SHA, preserving worker and all live data.

Run from the exact tagged source. Requires local prebuilt images. Drain failure
stops before mirror recreation; never marks unfinished work complete.
"""
import argparse
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, nullcontext
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from drain import change
from persistent_rollback import replace_revision
from release_evidence import verify


def run(args,root):
    env={k:v for k,v in os.environ.items() if not k.startswith(('PUBLIC_','CARPOOL_','MIRROR_','COMPOSE_','DOCKER_'))}
    result=subprocess.run(args,cwd=root,capture_output=True,text=True,env=env)
    if result.returncode:
        raise RuntimeError('release_command_failed')
    return result.stdout


def promote(root,tag,sha,services,*,bootstrap=False,timeout=900,
            evidence_provider=None,project=None,compose_files=None,expected_images=None,lock_held=False):
    root=Path(root).resolve()
    if not 0 <= timeout <= 1800:
        raise ValueError('invalid_drain_timeout')
    if not re.fullmatch(r'v\d+\.\d+\.\d+',tag) or not re.fullmatch(r'[0-9a-f]{40}',sha):
        raise ValueError('invalid_release_identity')
    if not services or set(services)-{'site','mirror'}:
        raise ValueError('invalid_services')
    if bootstrap and set(services)!={'site','mirror'}:
        raise ValueError('bootstrap_requires_site_and_mirror')
    evidence = (evidence_provider(sha) if evidence_provider else
                verify(root/'test-evidence'/sha,sha,'/etc/chatshare-release/test-evidence.pub'))
    database=root/'site-state/public.sqlite3'
    release=root/'releases'/tag
    files=compose_files or ['compose.yml','compose.cutover.yml']
    if any(Path(f).name!=f or not f.endswith(('.yml','.yaml','.json')) for f in files):
        raise ValueError('invalid_compose_files')
    if project and not re.fullmatch(r'[a-z0-9][a-z0-9_-]+',project):
        raise ValueError('invalid_compose_project')
    args=['docker','compose'] + (['--project-name',project] if project else [])
    for name in files:args+=['-f',name]
    args+=['--profile','cutover']
    container_prefix=project or 'chatshare-public-production'
    with (nullcontext() if lock_held else (root/'.release.lock').open('a')) as lock:
        if lock is not None:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if release.exists():raise ValueError('release_exists_inspect_before_resume')
        prior={};images={}
        with closing(sqlite3.connect(f'{database.as_uri()}?mode=ro',uri=True)) as c:
            schema=c.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]
            if c.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('database_invalid')
        for service in services:
            meta=json.loads(run(['docker','image','inspect',f'chatshare-public-{service}:{sha}'],root))[0]
            labels=meta['Config']['Labels']
            if labels.get('org.opencontainers.image.revision')!=sha:raise ValueError('source_mismatch')
            if not int(labels['chatshare.schema_min'])<=schema<=int(labels['chatshare.schema_max']):raise ValueError('incompatible_schema')
            old=json.loads(run(['docker','inspect',f'{container_prefix}-{service}-1'],root))[0]
            if expected_images and old['Image']!=expected_images.get(service):
                raise ValueError('production_changed_since_plan')
            prior[service]={'image':old['Image'],'revision':old['Config']['Labels']['org.opencontainers.image.revision']}
            images[service]=meta['Id']
        release.mkdir(mode=0o700)
        for name in ['.env']+files:
            shutil.copyfile(root/name,release/name);(release/name).chmod(0o600)
        (release/'prior-services.json').write_text(json.dumps(prior))
        (release/'evidence.json').write_text(json.dumps(evidence))
        with closing(sqlite3.connect(f'{database.as_uri()}?mode=ro',uri=True)) as c:
            with closing(sqlite3.connect(release/'public-before.sqlite3')) as b:c.backup(b)
        (release/'public-before.sqlite3').chmod(0o600)
        def install(service):
            key='PUBLIC_REVISION' if service=='site' else 'PUBLIC_MIRROR_REVISION'
            content=replace_revision((root/'.env').read_text(),key,sha)
            temp=root/'.release.env.tmp'
            with temp.open('w') as f:
                os.chmod(temp,0o600);f.write(content);f.flush();os.fsync(f.fileno())
            temp.replace(root/'.env')
            run(args+['config','--quiet'],root)
            if project:
                config=json.loads(run(args+['config','--format','json'],root))
                if config['services'][service]['image']!=f'chatshare-public-{service}:{sha}':
                    raise ValueError('compose_image_override_mismatch')
            run(args+['up','-d','--no-deps','--no-build','--pull','never','--timeout','60',service],root)
            current=json.loads(run(['docker','inspect',f'{container_prefix}-{service}-1'],root))[0]
            if current['Image']!=images[service] or not current['State']['Running']:raise RuntimeError('runtime_mismatch')
        try:
            if bootstrap:install('site')
            # Site-only changes use Uvicorn's graceful request shutdown; they
            # do not terminate mirror streams or need to drain upstream work.
            if 'mirror' in services:
                change(database,tag,'begin')
                deadline=time.monotonic()+timeout
                while change(database,tag,'status')['running_tasks']:
                    if time.monotonic()>=deadline:
                        change(database,tag,'resume')
                        raise TimeoutError('drain_timeout_no_mirror_recreation')
                    time.sleep(5)
                change(database,tag,'seal')
            for service in services:
                if not(bootstrap and service=='site'):install(service)
            receipt={'tag':tag,'sha':sha,'images':images,'state':'deployed_smoke_required'}
            (release/'result.json').write_text(json.dumps(receipt))
            return receipt
        except Exception as exc:
            (release/'result.json').write_text(json.dumps({'state':'incomplete','error_type':type(exc).__name__}))
            raise


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',default='/home/ubuntu/chatshare-public-benefit/production')
    p.add_argument('--tag',required=True);p.add_argument('--sha',required=True)
    p.add_argument('--services',nargs='+',choices=['site','mirror'],required=True)
    p.add_argument('--bootstrap',action='store_true');p.add_argument('--timeout',type=int,default=900)
    a=p.parse_args()
    print(json.dumps(promote(a.root,a.tag,a.sha,a.services,bootstrap=a.bootstrap,timeout=a.timeout)))
