#!/usr/bin/env python3
"""Rollback an immutable compatible release set; never a single service tag."""
import argparse
import hashlib
import json
import re
import socket
import subprocess
import tempfile
from pathlib import Path

SERVICES = {'carpool', 'mirror', 'worker'}
PROOFS = {'entry_consume', 'entry_validate', 'binding_isolation', 'send_completed'}
HOST_ITEMS = {'runtime', 'relay', 'chrome', 'novnc', 'config_protocol'}


def run(args, **kw):
    result = subprocess.run(args, capture_output=True, text=True, timeout=180, **kw)
    if result.returncode:
        raise RuntimeError('release command failed: ' + args[0])
    return result.stdout.strip()


def docker(*args):
    return run(['sudo', '-n', 'docker', *args])


def validate_manifest(doc, environment, hostname):
    if doc.get('schema_version') != 1 or set(doc.get('services', {})) != SERVICES:
        raise ValueError('a complete three-service release manifest is required')
    target = doc['target']
    if target['environment_id'] != environment or target['hostname'] != hostname:
        raise ValueError('rollback target mismatch')
    if doc.get('protocol') != {'binding': 2, 'slot_jobs': 2}:
        raise ValueError('unsupported binding/worker protocol combination')
    if doc.get('compatible_schema') != 19:
        raise ValueError('release set is not declared schema-19 compatible')
    validate_host_inventory(doc.get('host_inventory', {}))
    if not all(target.get(k) for k in ('base','chat','db_path','db_source')):
        raise ValueError('incomplete target identity')
    if not Path(target['db_path']).is_absolute() or not Path(target['db_source']).is_absolute():
        raise ValueError('absolute database paths required')
    seen = set()
    containers = set()
    for _name, service in doc['services'].items():
        if not re.fullmatch(r'[^\s]+@sha256:[a-f0-9]{64}', service['image']):
            raise ValueError('immutable image digest required')
        if not all(service.get(k) for k in ('container', 'compose_dir', 'compose_file', 'compose_service')):
            raise ValueError('incomplete service target')
        if not all(Path(service[k]).is_absolute() for k in ('compose_dir','compose_file')):
            raise ValueError('absolute compose paths required')
        project = service.get('compose_project', '')
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', project):
            raise ValueError('fixed compose project required')
        mapping = (project, service['compose_service'])
        if mapping in seen or service['container'] in containers:
            raise ValueError('duplicate service mapping')
        seen.add(mapping)
        containers.add(service['container'])
        if not re.fullmatch(r'[A-Za-z0-9_.-]+',service['container']):
            raise ValueError('invalid container')
    probe = doc['probe']
    path = Path(probe['program'])
    if not path.is_absolute() or hashlib.sha256(path.read_bytes()).hexdigest() != probe['sha256']:
        raise ValueError('protocol probe hash mismatch')


def validate_host_inventory(inventory, *, require_values=True):
    if not isinstance(inventory, dict) or set(inventory) != HOST_ITEMS:
        raise ValueError('incomplete host runtime inventory')
    for name, item in inventory.items():
        required = {'path', 'version', 'version_path', 'sha256', 'version_kind'}
        if name in ('chrome','novnc'):
            required |= {'source_path','source_sha256'}
        if not isinstance(item, dict) or set(item) != required:
            raise ValueError('invalid host inventory item: ' + name)
        for key in ('path', 'version_path'):
            path = item[key]
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise ValueError('absolute host inventory path required: ' + name)
        if item['version_kind'] not in ('text', 'json', 'chrome_package'):
            raise ValueError('unknown host version source: ' + name)
        if item['version_kind'] == 'chrome_package' and name != 'chrome':
            raise ValueError('chrome package version source mismatch')
        if name == 'chrome' and item['version_kind'] != 'chrome_package':
            raise ValueError('Chrome requires installed package version check')
        if name in ('chrome','novnc'):
            if not Path(item['source_path']).is_absolute() or not re.fullmatch(r'[a-f0-9]{64}', item['source_sha256']):
                raise ValueError('pinned source package path/hash required')
            if require_values and item['source_sha256'] == '0'*64:
                raise ValueError('source package placeholder')
        if name == 'chrome' and require_values and not re.fullmatch(r'\d+\.\d+\.\d+\.\d+-\d+', item['version']):
            raise ValueError('full Chrome package version required')
        version = item['version']
        digest = item['sha256']
        if not isinstance(version, str) or not version.strip() or not re.fullmatch(r'[a-f0-9]{64}', str(digest)):
            raise ValueError('host inventory version/hash required: ' + name)
        if require_values and (version.startswith('REPLACE_') or digest == '0' * 64):
            raise ValueError('host inventory placeholder: ' + name)


def _path_sha256(path):
    path = Path(path)
    if any(part.is_symlink() for part in (path, *path.parents)) or not path.exists():
        raise ValueError('host artifact missing or symlink: ' + str(path))
    if path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    if not path.is_dir():
        raise ValueError('invalid host artifact path')
    digest = hashlib.sha256()
    for child in sorted(path.rglob('*')):
        if child.is_symlink():
            raise ValueError('host artifact contains symlink')
        if child.is_file():
            relative = child.relative_to(path).as_posix().encode()
            digest.update(len(relative).to_bytes(4, 'big'))
            digest.update(relative)
            digest.update(bytes.fromhex(hashlib.sha256(child.read_bytes()).hexdigest()))
    return digest.hexdigest()


def installed_chrome_version():
    return run(['dpkg-query', '-W', '-f=${Version}', 'google-chrome-stable'])


def verify_host_inventory(inventory):
    """Verify installed host dependencies without loading private configs."""
    validate_host_inventory(inventory)
    observed = {}
    for name, item in inventory.items():
        if _path_sha256(item['path']) != item['sha256']:
            raise ValueError('host artifact hash mismatch: ' + name)
        if name in ('chrome','novnc') and _path_sha256(item['source_path']) != item['source_sha256']:
            raise ValueError('host source package hash mismatch: ' + name)
        if item['version_kind'] == 'chrome_package':
            actual = installed_chrome_version()
            if Path(item['version_path']).read_text().strip() != item['version']:
                raise ValueError('host artifact version sidecar mismatch: chrome')
        elif item['version_kind'] == 'json':
            actual = json.loads(Path(item['version_path']).read_text()).get('version')
        else:
            actual = Path(item['version_path']).read_text().strip()
        if str(actual) != item['version']:
            raise ValueError('host artifact version mismatch: ' + name)
        observed[name] = {'version': str(actual), 'sha256': item['sha256']}
    protocol = json.loads(Path(inventory['config_protocol']['path']).read_text())
    if protocol.get('version') != 1 or protocol.get('compatible_schema') != 19:
        raise ValueError('host config protocol/schema mismatch')
    if protocol.get('artifact_paths') != {k: inventory[k]['path'] for k in HOST_ITEMS - {'config_protocol'}}:
        raise ValueError('host config artifact path mismatch')
    paths = protocol.get('config_paths', [])
    if not paths or any(not Path(p).is_absolute() or not Path(p).is_file() for p in paths):
        raise ValueError('private config path missing')
    units = protocol.get('units', {})
    if set(units) != {'runtime','relay'}:
        raise ValueError('host service units required')
    for name, unit in units.items():
        if _path_sha256(unit['path']) != unit['sha256']:
            raise ValueError('host service unit hash mismatch')
        text = Path(unit['path']).read_text()
        if inventory[name]['path'] not in text:
            raise ValueError('host service unit artifact path mismatch')
    return observed


def preflight(doc):
    target, services = doc['target'], doc['services']
    verify_host_inventory(doc.get('host_inventory', {}))
    observed = json.loads(docker('exec', services['carpool']['container'], 'python', '-m', 'carpool.e2e_identity'))
    if observed != {k:target[k] for k in ('environment_id','base','chat','db_path')}:
        raise ValueError('running target identity mismatch')
    code = "import sqlite3,sys; c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True); print(c.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0])"
    migration = int(docker('exec',services['carpool']['container'],'python','-c',code,target['db_path']))
    ids = {}
    for name, service in services.items():
        image = json.loads(docker('image','inspect',service['image']))[0]
        labels = image['Config'].get('Labels') or {}
        if (labels.get('chatshare.service') != name
                or labels.get('chatshare.binding_protocol') != '2'
                or labels.get('chatshare.slot_jobs_protocol') != '2'
                or not int(labels.get('chatshare.schema_min',-1)) <= migration <= int(labels.get('chatshare.schema_max',-1))):
            raise ValueError('image protocol/schema incompatibility: ' + name)
        if service['image'] not in image.get('RepoDigests',[]):
            raise ValueError('image digest does not match manifest')
        ids[name] = image['Id']
    compose_preflight(doc)
    return ids


def compose_args(service):
    return ['compose', '--project-name', service['compose_project'], '--project-directory',
            service['compose_dir'], '-f', service['compose_file']]


def compose_preflight(doc):
    """Bind every read identity to the exact Compose write target before any up."""
    target = doc['target']
    configs = {}
    for name, service in doc['services'].items():
        args = compose_args(service)
        key = tuple(args)
        if key not in configs:
            # Keep env_file secrets unresolved; never emit rendered config.
            configs[key] = json.loads(docker(*args, 'config', '--format', 'json', '--no-env-resolution'))
        config = configs[key]
        rendered = config['services'][service['compose_service']]
        if config.get('name') != service['compose_project'] or rendered.get('container_name') != service['container']:
            raise ValueError('compose target/container mismatch')
        env = rendered.get('environment') or {}
        expected = {'CARPOOL_ENVIRONMENT_ID':target['environment_id']}
        if name in ('carpool','worker'):
            expected.update(CARPOOL_DB=target['db_path'], CARPOOL_ORIGIN=target['base'], CARPOOL_MIRROR_ORIGIN=target['chat'])
            mounts = rendered.get('volumes', [])
            if not any(v.get('type') == 'bind' and v.get('source') == target['db_source']
                       and v.get('target') == str(Path(target['db_path']).parent) for v in mounts):
                raise ValueError('compose database mount mismatch')
        else:
            expected.update(MIRROR_PUBLIC_ORIGIN=target['chat'], MIRROR_CARPOOL_PUBLIC=target['base'])
        if any(env.get(k) != v for k, v in expected.items()):
            raise ValueError('compose environment/origin mismatch')
        current = json.loads(docker('inspect', service['container']))[0]
        labels = current.get('Config', {}).get('Labels') or {}
        if (labels.get('com.docker.compose.project') != service['compose_project'] or
                labels.get('com.docker.compose.service') != service['compose_service']):
            raise ValueError('running compose ownership mismatch')


def actual_versions(doc):
    observed = {}
    for name, service in doc['services'].items():
        try:
            value = json.loads(docker('inspect', service['container']))[0]
            observed[name] = {'image': value['Image'], 'running': bool(value['State']['Running'])}
        except (ValueError, RuntimeError, KeyError, OSError, subprocess.SubprocessError):
            observed[name] = {'image':'unknown', 'running':False}
    return observed


def verify(doc, ids, manifest):
    for name, service in doc['services'].items():
        running = json.loads(docker('inspect',service['container']))[0]
        if running['Image'] != ids[name] or not running['State']['Running']:
            raise RuntimeError('running release identity mismatch: ' + name)
    # The reviewed environment-specific probe must exercise real consume/validate,
    # two binding identities and a completed send. A 303 is not a protocol proof.
    proof = json.loads(run([doc['probe']['program'], '--manifest', str(manifest)]))
    if (proof.get('environment_id') != doc['target']['environment_id']
            or proof.get('images') != ids or any(proof.get(k) is not True for k in PROOFS)):
        raise RuntimeError('rollback protocol proof failed')


def rollback(manifest, environment, apply=False, recover=False):
    manifest = Path(manifest).resolve()
    doc = json.loads(manifest.read_text())
    validate_manifest(doc, environment, socket.gethostname())
    ids = preflight(doc)  # Complete preflight before the first mutation.
    if not apply:
        return 'validated; no changes'
    artifact = Path(tempfile.mkdtemp(prefix='release-set-'))
    try:
        apply_compatible_set(doc, artifact)
        verify_host_inventory(doc['host_inventory'])
        verify(doc,ids,manifest)
    except (ValueError,RuntimeError,OSError,subprocess.SubprocessError):
        partial = actual_versions(doc)
        recovered = False
        try:
            if not recover:
                raise RuntimeError('recovery requires explicit operator selection')
            # Every target image/schema pair passed preflight; retry the whole
            # immutable set so a one-shot mid-switch failure cannot leave mixed services.
            apply_compatible_set(doc, artifact, suffix='recovery')
            verify_host_inventory(doc['host_inventory'])
            observed = actual_versions(doc)
            recovered = all(observed[name].get('running') and observed[name].get('image') == ids[name]
                            for name in SERVICES)
            if not recovered:
                raise RuntimeError('compatible set identity mismatch')
        except (ValueError,RuntimeError,OSError,subprocess.SubprocessError):
            pass
        state = {'services':partial, 'recovery_services':actual_versions(doc),
                 'compatible_set_restored':recovered, 'host_inventory':doc['host_inventory'],
                 'compatible_schema':19,
                 'overrides':str(artifact), 'manifest':str(manifest)}
        (artifact / 'failure-state.json').write_text(json.dumps(state, indent=2))
        print(json.dumps(state))
        raise RuntimeError('release set incomplete; inspect retained state and verify compatible-set recovery') from None
    return 'release set rollback verified'


def apply_compatible_set(doc, directory, suffix='apply'):
    for name in ('carpool', 'mirror', 'worker'):
        service = doc['services'][name]
        override = Path(directory) / (suffix + '-' + name + '.json')
        override.write_text(json.dumps({'services': {
            service['compose_service']: {'image': service['image']}}}))
        run(['sudo','-n','docker',*compose_args(service),'-f',str(override),
             'up','-d','--no-deps','--no-build','--pull','never',service['compose_service']],
            cwd=service['compose_dir'])


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('manifest')
    parser.add_argument('--environment',required=True)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--recover-compatible-set',action='store_true')
    args=parser.parse_args()
    try:
        print(rollback(args.manifest,args.environment,args.apply,args.recover_compatible_set))
    except (KeyError,ValueError,RuntimeError,OSError,subprocess.SubprocessError):
        parser.exit(1,'release set refused or verification failed; inspect service state before retry\n')
