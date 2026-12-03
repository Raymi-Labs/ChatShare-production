"""Encrypted critical-state snapshots and isolated restore verification (stdlib/OpenSSL).

The origin holds only the recipient certificate. The offsite host owns the private
key and pulls ciphertext with a dedicated forced-command SSH key. Never restores
over a live path or starts application/scheduler processes during verification.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

MAX_BYTES = 2 * 1024**3


def digest(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def execute(argv, **kwargs):
    result = subprocess.run(argv, capture_output=True, **kwargs)
    if result.returncode:
        # Commands may access credentials; neither argv nor tool stderr is logged.
        raise RuntimeError('backup_command_failed')
    return result.stdout


def copy_state(source, target):
    if source.is_symlink():
        raise ValueError('symlink_in_state')
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with source.open('rb') as f:
        sqlite = f.read(16) == b'SQLite format 3\x00'
    if sqlite:
        with closing(sqlite3.connect(f'{source.as_uri()}?mode=ro', uri=True)) as live:
            with closing(sqlite3.connect(target)) as snapshot:
                live.backup(snapshot)
                if snapshot.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise RuntimeError('sqlite_snapshot_invalid')
    else:
        before = source.stat()
        shutil.copyfile(source, target)
        after = source.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise RuntimeError('source_changed_retry_next_run')
    target.chmod(0o600)


def create(config, dest, certificate):
    os.umask(0o077)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (dest / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(dir=dest, prefix='.snapshot-') as temporary:
            stage = Path(temporary) / 'state'
            stage.mkdir()
            for entry in config['sources']:
                source, relative = Path(entry['source']), Path(entry['target'])
                if relative.is_absolute() or '..' in relative.parts:
                    raise ValueError('invalid_target')
                if not source.exists():
                    if entry.get('optional'):
                        continue
                    raise RuntimeError('required_source_missing')
                paths = sorted(source.rglob('*')) if source.is_dir() else [source]
                for path in paths:
                    if path.is_symlink():
                        raise ValueError('symlink_in_state')
                    if not path.is_file() or path.name.endswith(('-wal', '-shm', '.lock', '.tmp')):
                        continue
                    if path.name in entry.get('exclude_names', []):
                        continue
                    target = stage / relative / path.relative_to(source) if source.is_dir() else stage / relative
                    if target.exists():
                        raise ValueError('duplicate_target')
                    copy_state(path.resolve(), target)
            files = {str(p.relative_to(stage)): {'sha256':digest(p), 'bytes':p.stat().st_size}
                     for p in stage.rglob('*') if p.is_file()}
            if sum(f['bytes'] for f in files.values()) > MAX_BYTES:
                raise RuntimeError('snapshot_budget_exceeded')
            release = config.get('release', {})
            if config.get('containers'):
                inspected = json.loads(execute(['docker', 'inspect', *config['containers']]))
                release = {c['Name']: {'image': c['Image'], 'revision': c['Config']['Labels'].get('org.opencontainers.image.revision')} for c in inspected}
            manifest = {'version':1, 'created_utc':datetime.datetime.now(datetime.UTC).isoformat(),
                        'files':files, 'excluded':config.get('excluded', []), 'release':release}
            (stage / 'manifest.json').write_text(json.dumps(manifest))
            plain = Path(temporary) / 'state.tar.gz'
            with tarfile.open(plain, 'w:gz') as archive:
                for path in sorted(stage.rglob('*')):
                    if path.is_file():
                        archive.add(path, arcname=str(path.relative_to(stage)), recursive=False)
            encrypted = Path(temporary) / 'snapshot.cms'
            execute(['openssl','cms','-encrypt','-binary','-aes-256-gcm','-outform','DER',
                     '-in',str(plain),'-out',str(encrypted),str(certificate)])
            stamp = datetime.datetime.now(datetime.UTC).strftime('%Y%m%dT%H%M%S%fZ')
            name = f'chatshare-{stamp}-{digest(encrypted)[:16]}.cms'
            result = dest / name
            # New immutable file: never replace an earlier backup.
            os.link(encrypted, result)
            result.chmod(0o600)
            # Only snapshots produced by this tool, ordered by generation timestamp.
            import re
            generations = sorted(p for p in dest.glob('chatshare-*.cms')
                                 if re.fullmatch(r'chatshare-\d{8}T\d{12}Z-[a-f0-9]{16}\.cms', p.name))
            for old in generations[:-max(1, int(config.get('keep', 14)))]:
                old.unlink()
            return {'file':name, 'sha256':digest(result), 'bytes':result.stat().st_size, 'files':len(files)}


def restore(ciphertext, private_key, dest):
    dest = Path(dest)
    if dest.exists():
        raise ValueError('restore_target_must_not_exist')
    os.umask(0o077)
    # Keep unauthenticated plaintext private until CMS verifies the GCM tag.
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix='.decrypt-') as temporary:
        plain = Path(temporary) / 'snapshot.tar.gz'
        execute(['openssl','cms','-decrypt','-binary','-inform','DER','-inkey',str(private_key),
                 '-in',str(ciphertext),'-out',str(plain)])
        stage = Path(temporary) / 'restore'
        stage.mkdir()
        with tarfile.open(plain) as archive:
            members = archive.getmembers()
            if sum(m.size for m in members) > MAX_BYTES or len(members) > 100000:
                raise ValueError('restore_budget_exceeded')
            names = set()
            for member in members:
                p = Path(member.name)
                if not member.isfile() or p.is_absolute() or '..' in p.parts or member.name in names:
                    raise ValueError('unsafe_archive')
                names.add(member.name)
            archive.extractall(stage, filter='data')
        manifest = json.loads((stage / 'manifest.json').read_text())
        if manifest['version'] != 1 or names != set(manifest['files']) | {'manifest.json'}:
            raise ValueError('manifest_mismatch')
        sqlite_count = 0
        for name, expected in manifest['files'].items():
            path = stage / name
            if path.stat().st_size != expected['bytes'] or digest(path) != expected['sha256']:
                raise ValueError('restore_hash_mismatch')
            path.chmod(0o600)
            with path.open('rb') as f:
                is_sqlite = f.read(16) == b'SQLite format 3\x00'
            if is_sqlite:
                with closing(sqlite3.connect(path)) as c:
                    if c.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or c.execute('PRAGMA foreign_key_check').fetchone():
                        raise ValueError('restored_database_invalid')
                    # Actual write/read on the isolated copy; roll back the probe.
                    c.execute('BEGIN')
                    c.execute('CREATE TABLE __offsite_restore_probe (value INTEGER)')
                    c.execute('INSERT INTO __offsite_restore_probe VALUES (42)')
                    assert c.execute('SELECT value FROM __offsite_restore_probe').fetchone()[0] == 42
                    c.rollback()
                sqlite_count += 1
        stage.rename(dest)
    return {'files_verified':len(manifest['files']), 'sqlite_read_write_verified':sqlite_count,
            'snapshot_created_utc':manifest['created_utc']}


def pull(config):
    os.umask(0o077)
    dest = Path(config['destination'])
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (dest / '.pull.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(dir=dest, prefix='.pull-') as temporary:
            encrypted = Path(temporary) / 'download.cms'
            with encrypted.open('wb') as output:
                result = subprocess.run(['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',
                    '-o','ConnectTimeout=15','-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3',
                    '-o','IdentitiesOnly=yes','-i',config['ssh_key'],'-o',f'UserKnownHostsFile={config["known_hosts"]}',
                    config['source']], stdout=output, stderr=subprocess.DEVNULL, timeout=600)
            if result.returncode or encrypted.stat().st_size > MAX_BYTES:
                raise RuntimeError('offsite_pull_failed')
            sha = digest(encrypted)
            saved = dest / f'chatshare-{sha}.cms'
            receipt = restore(encrypted, config['private_key'], Path(temporary) / 'restored')
            snapshot_time = datetime.datetime.fromisoformat(receipt['snapshot_created_utc'])
            if (datetime.datetime.now(datetime.UTC)-snapshot_time).total_seconds() > 36*3600:
                raise RuntimeError('stale_source_snapshot')
            if saved.exists():
                if digest(saved) != sha:
                    raise RuntimeError('stored_snapshot_corrupt')
                return {'result':'already_verified','sha256':sha, **receipt}
            os.link(encrypted, saved)
            receipt.update({'sha256':sha,'result':'offsite_restore_verified'})
            saved.with_suffix('.verified.json').write_text(json.dumps(receipt))
            # Retain verified generations only; preserve unknown/manual artifacts.
            good=sorted((p for p in dest.glob('chatshare-*.cms') if p.with_suffix('.verified.json').exists()), key=lambda p:p.stat().st_mtime)
            for old in good[:-int(config.get('keep',14))]:
                old.unlink()
                old.with_suffix('.verified.json').unlink()
            return receipt


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['create','restore','pull'])
    parser.add_argument('--config')
    parser.add_argument('--destination')
    parser.add_argument('--certificate')
    parser.add_argument('--ciphertext')
    parser.add_argument('--private-key')
    args=parser.parse_args()
    try:
        if args.action=='create':
            result=create(json.loads(Path(args.config).read_text()),args.destination,args.certificate)
        elif args.action=='pull':
            result=pull(json.loads(Path(args.config).read_text()))
        else:
            result=restore(args.ciphertext,args.private_key,args.destination)
        print(json.dumps(result))
    except Exception as exc:
        # No source values, credential-bearing filenames or subprocess stderr.
        print(json.dumps({'result':'failed','error_type':type(exc).__name__}))
        raise SystemExit(1)
