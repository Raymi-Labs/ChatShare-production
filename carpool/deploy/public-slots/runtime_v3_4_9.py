#!/usr/bin/env python3
"""Explicit, idle-only host runtime rollout. Never changes account/profile/DB data."""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path('/home/ubuntu/chatshare-public-benefit')
PROD = ROOT / 'production'
CONFIG = PROD / 'slot-controller/config.json'
CONTROLLER = 'chatshare-public-slot-controller.service'
WORKER = 'chatshare-public-production-worker-1'
SLOTS = tuple('vm-plus-pool-'+str(i) for i in range(1,5)) + ('vm-pro-dual',
    'pb-slot-261801a508053e38', 'pb-slot-53b29bbda631293e',
    'pb-slot-890796d075996c3d', 'pb-slot-924bd98ebf704287')
FILES = ('service.py','capture.py','session_import.py','proxy_bridge.py','controller.py','requirements.txt')
DROP = 'zzzz-runtime-v3-4-9.conf'


def command(*args):
    p = subprocess.run(args, capture_output=True, text=True, timeout=90)
    if p.returncode:
        raise RuntimeError('command_failed:'+args[0])
    return p.stdout.strip()


def props(unit):
    text = command('systemctl','show',unit,'-p','WorkingDirectory','-p','ExecStart',
                   '-p','ActiveState','-p','DropInPaths')
    return dict(line.split('=',1) for line in text.splitlines() if '=' in line)


def python_for(state):
    match = re.search(r'path=([^ ;]+)',state['ExecStart'])
    if not match or not Path(match[1]).is_file():
        raise RuntimeError('python_unavailable')
    return match[1]


def unit_for(slot):
    return 'chatshare-linux-chrome@'+slot+'.service'


def drop_for(unit):
    return Path('/etc/systemd/system') / (unit+'.d') / DROP


def write(path, text, mode=0o600):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp = path.with_name(path.name+'.runtime-tmp')
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,mode)
    with os.fdopen(fd,'w') as out:
        out.write(text);out.flush();os.fsync(out.fileno())
    os.replace(temp,path)


def health(slot, *, rollback_idle=False):
    if rollback_idle and props(unit_for(slot))["ActiveState"] in ("inactive", "failed"):
        # An explicitly stopped unit has no browser lease; permit repair after failed start.
        if command("systemctl", "show", unit_for(slot), "-p", "MainPID", "--value") == "0":
            return True
    cfg=json.loads((Path('/etc/chatshare-linux-chrome')/(slot+'.json')).read_text())
    req=urllib.request.Request('http://127.0.0.1:'+str(int(cfg['port']))+'/health',
        headers={'Authorization':'Bearer '+cfg['api_key']})
    with urllib.request.urlopen(req,timeout=5) as response:
        data=json.load(response)
    if data.get('browser_running') is not False or (not rollback_idle and (not data.get('running') or not data.get('ready'))):
        raise RuntimeError('runtime_not_idle_ready:'+slot)
    return True


def wait_health(slot):
    for _ in range(15):
        try:return health(slot)
        except Exception:time.sleep(1)
    raise RuntimeError('runtime_health_failed:'+slot)


def idle_database():
    db=sqlite3.connect('file:'+str(PROD/'site-state/public.sqlite3')+'?mode=ro',uri=True)
    try:
        queries=(
            "SELECT count(*) FROM chrome_imports WHERE state NOT IN ('committed','cancelled','expired','failed')",
            "SELECT count(*) FROM public_slot_operations WHERE state IN ('queued','running')",
            "SELECT count(*) FROM jobs WHERE state IN ('queued','running')",
            "SELECT count(*) FROM slot_jobs WHERE state IN ('queued','running')")
        if any(db.execute(q).fetchone()[0] for q in queries):
            raise RuntimeError('active_import_or_job')
    finally:db.close()


def worker_state():
    all_workers=command('docker','ps','-a','--filter','label=com.docker.compose.project=chatshare-public-production',
        '--filter','label=com.docker.compose.service=worker','--format','{{.Names}}').splitlines()
    if all_workers != [WORKER]:raise RuntimeError('production_worker_not_unique')
    return command('docker','inspect','--format','{{.State.Running}}',WORKER)=='true'


def controller_update(fields):
    # Preserve private configuration and its ownership; only these two fields change.
    stat=CONFIG.stat();cfg=json.loads(CONFIG.read_text())
    cfg.update({k:fields[k] for k in ('runtime_dir','python')})
    write(CONFIG,json.dumps(cfg,indent=2)+'\n',0o600)
    os.chown(CONFIG,stat.st_uid,stat.st_gid)


def restore_drop(unit, saved):
    path=drop_for(unit)
    if saved is None:path.unlink(missing_ok=True)
    else:write(path,saved,0o644)


def verify_target(unit, directory, executable):
    state=props(unit)
    if state['WorkingDirectory'] != str(directory) or python_for(state)!=executable:
        raise RuntimeError('effective_unit_mismatch:'+unit)


def apply(sha,tag):
    source=ROOT/'builds'/sha/'deploy/linux-chrome'
    artifact=Path('/opt/chatshare-linux-chrome/releases')/tag/'runtime'
    backup=PROD/'releases'/tag/'runtime-rollout'
    if artifact.exists() or backup.exists():raise RuntimeError('immutable_target_exists')
    if any(not (source/n).is_file() or (source/n).is_symlink() for n in FILES):
        raise RuntimeError('source_incomplete')
    idle_database()
    running=worker_state()
    states={unit_for(s):props(unit_for(s)) for s in SLOTS}
    if any(s['ActiveState']!='active' for s in states.values()):raise RuntimeError('runtime_not_active')
    for slot in SLOTS:
        health(slot)
        prior=Path(states[unit_for(slot)]['WorkingDirectory'])/'requirements.txt'
        if not prior.is_file() or prior.read_bytes()!=(source/'requirements.txt').read_bytes():
            raise RuntimeError('runtime_dependencies_differ:'+slot)
    controller=props(CONTROLLER)
    if controller['ActiveState']!='active':raise RuntimeError('controller_not_active')
    cfg=json.loads(CONFIG.read_text())
    backup.mkdir(parents=True,mode=0o700)
    manifest={'sha':sha,'tag':tag,'worker_was_running':running,'states':states,
        'controller_state':controller,'controller_fields':{k:cfg[k] for k in ('runtime_dir','python')},
        'drops':{u:drop_for(u).read_text() if drop_for(u).exists() else None for u in (*states,CONTROLLER)},
        'hashes':{n:hashlib.sha256((source/n).read_bytes()).hexdigest() for n in FILES}}
    write(backup/'manifest.json',json.dumps(manifest,indent=2)+'\n')
    artifact.mkdir(parents=True)
    for name in FILES:shutil.copyfile(source/name,artifact/name)
    write(artifact/'VERSION',tag+'\n',0o644)
    write(artifact/'SOURCE_SHA',sha+'\n',0o644)
    controller_stopped=False
    try:
        if running:command('docker','stop','--time','60',WORKER)
        idle_database()
        command('systemctl','stop',CONTROLLER);controller_stopped=True
        for slot in SLOTS:
            health(slot)
            unit=unit_for(slot);executable=python_for(states[unit])
            # Match installed dependencies exactly; no pip/Chrome changes in this rollout.
            prior=Path(states[unit]['WorkingDirectory'])/'requirements.txt'
            if not prior.is_file() or prior.read_bytes()!=(artifact/'requirements.txt').read_bytes():
                raise RuntimeError('runtime_dependencies_differ:'+slot)
            idle_database()
            write(drop_for(unit),'[Service]\nWorkingDirectory='+str(artifact)+'\nExecStart=\nExecStart='+
                executable+' service.py --config /etc/chatshare-linux-chrome/'+slot+
                '.json --apply --safe-diagnostics\nStandardError=journal\n',0o644)
            command('systemctl','daemon-reload')
            verify_target(unit,artifact,executable)
            command('systemctl','restart',unit);wait_health(slot)
        executable=python_for(controller)
        controller_update({'runtime_dir':str(artifact),'python':executable})
        write(drop_for(CONTROLLER),'[Service]\nWorkingDirectory='+str(artifact)+'\nExecStart=\nExecStart='+
            executable+' '+str(artifact/'controller.py')+' --config '+str(CONFIG)+'\n',0o644)
        command('systemctl','daemon-reload')
        verify_target(CONTROLLER,artifact,executable)
        command('systemctl','start',CONTROLLER);controller_stopped=False
        if props(CONTROLLER)['ActiveState']!='active':raise RuntimeError('controller_start_failed')
        write(backup/'completed','verified idle runtimes; business E2E remains required\n')
    finally:
        try:
            if controller_stopped:command('systemctl','start',CONTROLLER)
        finally:
            if running:command('docker','start',WORKER)
    return {'mode':'apply','tag':tag,'sha':sha,'runtime_count':len(SLOTS),'backup':str(backup)}


def rollback(tag, execute=False):
    backup=PROD/'releases'/tag/'runtime-rollout'
    manifest=json.loads((backup/'manifest.json').read_text())
    if manifest['tag']!=tag or set(manifest['states'])!={unit_for(s) for s in SLOTS}:
        raise RuntimeError('rollback_manifest_invalid')
    if not execute:return {'mode':'rollback-preview','tag':tag,'runtime_count':len(SLOTS),'preserves':'database, profiles, proxies, ports'}
    idle_database();running=worker_state()
    for slot in SLOTS:health(slot,rollback_idle=True)
    controller_running=props(CONTROLLER)['ActiveState']=='active'
    try:
        if running:command('docker','stop','--time','60',WORKER)
        idle_database()
        if controller_running:command('systemctl','stop',CONTROLLER)
        for slot in SLOTS:
            health(slot,rollback_idle=True);idle_database();unit=unit_for(slot)
            restore_drop(unit,manifest['drops'][unit]);command('systemctl','daemon-reload')
            old=manifest['states'][unit]
            verify_target(unit,old['WorkingDirectory'],python_for(old))
            command('systemctl','restart',unit);wait_health(slot)
        controller_update(manifest['controller_fields'])
        restore_drop(CONTROLLER,manifest['drops'][CONTROLLER]);command('systemctl','daemon-reload')
    finally:
        try:
            if controller_running:command('systemctl','start',CONTROLLER)
        finally:
            if running:command('docker','start',WORKER)
    return {'mode':'rollback','tag':tag,'runtime_count':len(SLOTS)}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=('apply','rollback-preview','rollback'))
    parser.add_argument('--sha');parser.add_argument('--tag',required=True)
    parser.add_argument('--execute',action='store_true',help='explicit mutation flag')
    args=parser.parse_args()
    if not re.fullmatch(r'v\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?',args.tag):parser.error('invalid tag')
    if args.mode=='apply' and not re.fullmatch(r'[0-9a-f]{40}',args.sha or ''):parser.error('full SHA required')
    if args.mode!='rollback-preview' and not args.execute:parser.error('--execute required')
    if os.geteuid()!=0:parser.error('root required')
    with open('/run/lock/chatshare-runtime-rollout.lock','w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        result=apply(args.sha,args.tag) if args.mode=='apply' else rollback(args.tag,args.mode=='rollback')
    print(json.dumps(result))


if __name__=='__main__':
    try:main()
    except Exception as exc:
        # No raw subprocess output, configuration, HTTP response or traceback.
        print(json.dumps({'ok':False,'error_class':type(exc).__name__}),file=sys.stderr)
        sys.exit(1)
