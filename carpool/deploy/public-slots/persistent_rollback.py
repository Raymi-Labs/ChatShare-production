"""Persist exact prior image selection before recreating a service.

Never restores a database. Caller owns maintenance/drain and post-rollback smoke.
"""
import fcntl
import json
import os
import re
import subprocess
from contextlib import nullcontext
from pathlib import Path

KEYS={'site':'PUBLIC_REVISION','mirror':'PUBLIC_MIRROR_REVISION','worker':'PUBLIC_WORKER_REVISION'}


def selected(content, key):
    values=[line.partition('=')[2] for line in content.splitlines() if line.startswith(key+'=')]
    if len(values)!=1:
        raise ValueError('missing_or_duplicate_revision')
    return values[0]


def replace_revision(content,key,revision):
    selected(content,key)
    if not re.fullmatch(r'[a-f0-9]{40}',revision):
        raise ValueError('invalid_prior_revision')
    return '\n'.join(key+'='+revision if line.startswith(key+'=') else line for line in content.splitlines())+'\n'


def command(args, root):
    env={k:v for k,v in os.environ.items() if not k.startswith(('PUBLIC_','CARPOOL_','MIRROR_','COMPOSE_','DOCKER_'))}
    p=subprocess.run(args,cwd=root,capture_output=True,text=True,env=env)
    if p.returncode:
        raise RuntimeError('rollback_command_failed')
    return p.stdout


def apply(root,release,service,expected_current,run=command,*,project=None,compose_files=None,lock_held=False):
    root,release=Path(root),Path(release)
    key=KEYS[service]
    prior=json.loads((release/'prior-services.json').read_text())[service]
    revision=prior['revision']
    if not re.fullmatch(r'[a-f0-9]{40}',revision) or not re.fullmatch(r'sha256:[a-f0-9]{64}',prior['image']):
        raise ValueError('invalid_prior_identity')
    if project and not re.fullmatch(r'[a-z0-9][a-z0-9_-]+',project):raise ValueError('invalid_project')
    if compose_files and any(Path(f).name!=f for f in compose_files):raise ValueError('invalid_compose_files')
    with (nullcontext() if lock_held else (root/'.release.lock').open('a')) as lock:
        if lock is not None:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        env=root/'.env';before=env.read_text()
        if selected(before,key) not in (expected_current,revision):
            raise ValueError('production_revision_changed')
        meta=json.loads(run(['docker','image','inspect',prior['image']],root))[0]
        if meta['Id']!=prior['image'] or meta['Config']['Labels']['org.opencontainers.image.revision']!=revision:
            raise ValueError('prior_image_mismatch')
        alias=f'chatshare-public-{service}:{revision}'
        # Verify existing immutable alias; never retag another image silently.
        existing=json.loads(run(['docker','image','ls','--no-trunc','--format','json',alias],root) or 'null')
        if existing and existing['ID']!=prior['image']:
            raise ValueError('immutable_alias_conflict')
        run(['docker','tag',prior['image'],alias],root)
        backup=release/f'rollback-{service}-before.env'
        if not backup.exists():
            with backup.open('x') as f:f.write(before)
            backup.chmod(0o600)
        temp=root/'.rollback.env.tmp'
        with temp.open('w') as f:
            os.chmod(temp,0o600);f.write(replace_revision(before,key,revision));f.flush();os.fsync(f.fileno())
        temp.replace(env)
        args=['docker','compose']+(['--project-name',project] if project else [])
        for name in compose_files or ['compose.yml','compose.cutover.yml']:args+=['-f',name]
        args+=['--profile','cutover']
        try:
            run(args+['config','--quiet'],root)
            if project:
                config=json.loads(run(args+['config','--format','json'],root))
                if config['services'][service]['image']!=alias:
                    raise ValueError('compose_image_override_mismatch')
            run(args+['up','-d','--no-deps','--no-build','--pull','never','--timeout','60',service],root)
            container=run(args+['ps','-q',service],root).strip()
            if not container or '\n' in container:
                raise RuntimeError('rollback_container_missing_or_ambiguous')
            actual=json.loads(run(['docker','inspect',container],root))[0]
            if actual['Image']!=prior['image'] or not actual['State']['Running']:
                raise RuntimeError('rollback_runtime_mismatch')
        except Exception:
            # Keep the intended prior selection even after an interrupted recreation.
            (release/f'rollback-{service}-result.json').write_text(json.dumps({'state':'incomplete','target_image':prior['image']}))
            raise
        receipt={'state':'restored_smoke_required','service':service,'revision':revision,'image':prior['image'],'persistent':True}
        (release/f'rollback-{service}-result.json').write_text(json.dumps(receipt))
        return receipt
