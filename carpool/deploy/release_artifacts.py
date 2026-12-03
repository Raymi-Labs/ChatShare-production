#!/usr/bin/env python3
"""Build/publish immutable images, generate a bound manifest, or pull saved digests.

Build/publish and load are explicit operator actions; generate is local only.
Inputs contain paths/identities, never credentials. Docker authentication stays in Docker.
"""
import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ('carpool','mirror','worker')


def execute(args):
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def generate(target, metadata, output):
    output = Path(output).resolve()
    if output.exists():
        raise ValueError('release directory already exists; preserve immutable manifest')
    for key in ('environment_id','hostname','base','chat','db_path','db_source','mirror_state',
                'compose_project','registry','release','private_dir'):
        if not target.get(key): raise ValueError('missing release target: '+key)
    for key in ('db_path','db_source','mirror_state','private_dir'):
        if not Path(target[key]).is_absolute(): raise ValueError('absolute path required: '+key)
    from release_set import validate_host_inventory
    validate_host_inventory(target.get('host_inventory', {}), require_values=False)
    if not re.fullmatch(r'v\d+\.\d+\.\d+(?:[-.][A-Za-z0-9.-]+)?',target['release']):
        raise ValueError('immutable version tag required')
    bridge = ipaddress.ip_network(target.get('bridge_subnet', '172.30.0.0/24'))
    gateway = ipaddress.ip_address(target.get('bridge_gateway', '172.30.0.1'))
    if gateway not in bridge or not any(bridge.subnet_of(ipaddress.ip_network(n)) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')):
        raise ValueError('private bridge subnet and gateway required')
    images={}
    for name in SERVICES:
        value=json.loads((Path(metadata)/(name+'.json')).read_text())
        digest=value['containerimage.digest']
        if not re.fullmatch(r'sha256:[a-f0-9]{64}',digest): raise ValueError('build digest missing')
        images[name]=target['registry'].rstrip('/')+'/'+name+'@'+digest
    output.mkdir(parents=True)
    project=target['compose_project']; private=target['private_dir']
    common={'CARPOOL_ENVIRONMENT_ID':target['environment_id'],'CARPOOL_DB':target['db_path'],
            'CARPOOL_ORIGIN':target['base'],'CARPOOL_MIRROR_ORIGIN':target['chat']}
    database={'type':'bind','source':target['db_source'],'target':str(Path(target['db_path']).parent)}
    configs={
        'carpool':{'environment':{**common,'CARPOOL_MIRROR_INTERNAL':'http://mirror:8899','CARPOOL_CHROME_CONFIG':'/run/private/chrome-routes.json'},
                   'env_file':[private+'/carpool.env'],'ports':['127.0.0.1:60412:8900'],'volumes':[database,
                       {'type':'bind','source':private+'/chrome-routes.json','target':'/run/private/chrome-routes.json','read_only':True}]},
        'mirror':{'environment':{'CARPOOL_ENVIRONMENT_ID':target['environment_id'],
            'MIRROR_PUBLIC_ORIGIN':target['chat'],'MIRROR_CARPOOL_PUBLIC':target['base'],
            'MIRROR_CARPOOL':'http://carpool:8900','MIRROR_STATE':'/state','MIRROR_SEAT_PAGE':'0'},
            'env_file':[private+'/mirror.env'],'ports':['127.0.0.1:60411:8899'],
            'volumes':[{'type':'bind','source':target['mirror_state'],'target':'/state'}]},
        'worker':{'environment':{**common,'SLOT_WORKER_CONFIG':'/run/private/worker.json'},
            'env_file':[private+'/carpool.env'], 'volumes':[database,
            {'type':'bind','source':private,'target':'/run/private','read_only':True}],
            'tmpfs':['/run:mode=700']},
    }
    manifest={'schema_version':1,'target':target,'protocol':{'binding':2,'slot_jobs':2},
              'host_inventory':target['host_inventory'],'compatible_schema':19,'services':{}}
    for name in SERVICES:
        container=project+'-'+name
        configs[name].update(image=images[name],container_name=container,restart='unless-stopped')
        manifest['services'][name]={'image':images[name],'container':container,'compose_project':project,
            'compose_dir':str(output),'compose_file':str(output/'compose.json'),'compose_service':name}
    (output/'compose.json').write_text(json.dumps({'name':project,'services':configs,'networks':{'default':{'driver':'bridge','ipam':{'config':[{'subnet':target.get('bridge_subnet','172.30.0.0/24'),'gateway':target.get('bridge_gateway','172.30.0.1')}]}}}},indent=2)+'\n')
    probe=output/'probe.py'
    probe.write_text('''#!/usr/bin/env python3
import argparse,json,subprocess,sys
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--manifest',required=True);a=p.parse_args()
doc=json.loads(Path(a.manifest).read_text())
result=subprocess.run(['sudo','-n','docker','exec','-i',doc['services']['worker']['container'],
 'python','/app/release_probe.py'],input=json.dumps(doc),text=True,capture_output=True,timeout=180)
if result.returncode: raise SystemExit('protocol probe failed')
proof=json.loads(result.stdout)
proof['images']={}
for name,service in doc['services'].items():
 r=subprocess.run(['sudo','-n','docker','inspect','--format','{{.Image}}',service['container']],text=True,capture_output=True,check=True)
 proof['images'][name]=r.stdout.strip()
print(json.dumps(proof))
''')
    probe.chmod(0o755)
    manifest['probe']={'program':str(probe),'sha256':hashlib.sha256(probe.read_bytes()).hexdigest()}
    (output/'release.json').write_text(json.dumps(manifest,indent=2)+'\n')
    return manifest


def main(argv=None):
    parser=argparse.ArgumentParser()
    sub=parser.add_subparsers(dest='action',required=True)
    build=sub.add_parser('build-publish');build.add_argument('--target',required=True);build.add_argument('--metadata',required=True)
    gen=sub.add_parser('generate');gen.add_argument('--target',required=True);gen.add_argument('--metadata',required=True);gen.add_argument('--output',required=True)
    pull=sub.add_parser('load');pull.add_argument('manifest')
    host=sub.add_parser('verify-host');host.add_argument('--inventory',required=True)
    hashed=sub.add_parser('hash-host-path');hashed.add_argument('path')
    args=parser.parse_args(argv)
    if args.action=='hash-host-path':
        from release_set import _path_sha256
        print(_path_sha256(args.path))
        return
    if args.action=='verify-host':
        from release_set import verify_host_inventory
        verify_host_inventory(json.loads(Path(args.inventory).read_text()))
        return
    if args.action=='load':
        doc=json.loads(Path(args.manifest).read_text())
        from release_set import validate_manifest
        validate_manifest(doc,doc['target']['environment_id'],doc['target']['hostname'])
        for name in SERVICES: execute(['docker','pull',doc['services'][name]['image']])
        return
    target=json.loads(Path(args.target).read_text())
    if args.action=='generate':
        generate(target,args.metadata,args.output);return
    revision=subprocess.check_output(['git','rev-parse',target['release']+'^{commit}'],cwd=ROOT,text=True).strip()
    if subprocess.check_output(['git','status','--porcelain'],cwd=ROOT,text=True).strip(): raise ValueError('build requires clean tree')
    if revision!=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(): raise ValueError('checkout approved tag before building')
    metadata=Path(args.metadata);metadata.mkdir(parents=True,exist_ok=True)
    for name in SERVICES:
        context=ROOT/({'carpool':'carpool','mirror':'mirror-mvp','worker':'.'}[name])
        dockerfile=ROOT/'carpool/deploy/chatshare-slot-worker/Dockerfile' if name=='worker' else context/'Dockerfile'
        execute(['docker','buildx','build','--platform','linux/amd64','--push','--build-arg','RELEASE_REVISION='+revision,
            '-f',str(dockerfile),'-t',target['registry'].rstrip('/')+'/'+name+':'+target['release'],
            '--metadata-file',str(metadata/(name+'.json')),str(context)])

if __name__=='__main__':
    try: main()
    except Exception: raise SystemExit('release artifact operation failed; inspect local inputs and Docker status')
