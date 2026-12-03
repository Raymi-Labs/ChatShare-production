#!/usr/bin/env python3
"""Idempotent private actor registry and scoped production test awards."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

ROOT=Path(__file__).resolve().parent
DEFAULT=Path.home()/'.chatshare-ops/release-acceptance'

def atomic_json(path,value):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    temp=path.with_suffix('.tmp')
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(fd,'w') as f:json.dump(value,f,indent=2)
    os.replace(temp,path)

def remote(payload,host,key):
    code=(ROOT/'resources_remote.py').read_text()
    code+='\nprint("ACCEPTANCE_RESULT="+json.dumps(main('+repr(payload)+')))\n'
    result=subprocess.run(['ssh','-F','/dev/null','-S','none','-i',str(key),'-o','IdentitiesOnly=yes','-o','BatchMode=yes','-o','ConnectTimeout=15',host,'docker exec -i chat-mirror python -'],input=code,text=True,capture_output=True,timeout=90)
    if result.returncode:
        # Server tracebacks can include private data. Retain only locally.
        raise RuntimeError('Remote resource operation failed (exit '+str(result.returncode)+'); '+result.stderr[-300:].replace(payload.get('password','__none__'),'[redacted]'))
    lines=[l for l in result.stdout.splitlines() if l.startswith('ACCEPTANCE_RESULT=')]
    if len(lines)!=1:raise RuntimeError('Missing resource receipt')
    return json.loads(lines[0].split('=',1)[1])

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['create','inspect','grant','cleanup'])
    p.add_argument('--run',required=True)
    p.add_argument('--roles',default='C,D,T,U,E')
    p.add_argument('--tier',choices=['plus','pro'])
    p.add_argument('--density',choices=['shared','solo'],default='shared')
    p.add_argument('--directory',type=Path,default=DEFAULT)
    p.add_argument('--host',default='root@198.12.92.210')
    p.add_argument('--key',type=Path,default=Path.home()/'.ssh/chatshare_deploy')
    a=p.parse_args()
    if not re.fullmatch(r'[a-zA-Z0-9-]{1,35}',a.run):p.error('Invalid run identifier')
    labels=a.roles.split(',')
    if not labels or any(x not in ['C','D','T','U','E'] for x in labels):p.error('Invalid roles')
    file=a.directory/'actors.json'
    registry=json.loads(file.read_text()) if file.exists() else {}
    actors=[]
    for label in labels:
        # One-time trial identities are fixed per run; formal actors are stable.
        name=label if label not in ('T','U') else label+'-'+a.run
        if name not in registry:
            if a.action!='create':p.error('Prepare roles with create first: '+name)
            registry[name]={'label':label,'email':'qa-'+name.lower()+'@acceptance.chatshare.test','password':secrets.token_urlsafe(30)}
        actors.append(registry[name])
    if a.action=='create':atomic_json(file,registry) # Credentials durable before mutation.
    payload={'action':a.action,'actors':actors,'run':a.run,'tier':a.tier,'density':a.density}
    if a.action=='grant' and not a.tier:p.error('grant requires --tier')
    receipt=remote(payload,a.host,a.key)
    atomic_json(a.directory/a.run/(a.action+'-'+str(a.tier)+'-'+a.density+'.json'),receipt)
    atomic_json(a.directory/a.run/'actors.json',actors)
    # Output role/state only; private identifiers stay in the receipt.
    print(json.dumps({'action':a.action,'roles':[x['label'] for x in actors],'states':[{'label':r['label'],'exists':r['exists'],'active_entitlements':sum(e['status']=='active' for e in r.get('entitlements',[]))} for r in receipt['actors']]}))
if __name__=='__main__':main()
