"""Prepare a private rollback copy; never alter either running environment.

Stop public admission and all pool writers before taking this snapshot. This
command does not stop services, return scheduler authority or resume rights.
"""
import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path

from .db import Db
from .public_environment import MARKER, validate
from .public_freeze_cli import _read
from .public_pool_transfer import TABLES


def _digest(path):
    with Path(path).open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def prepare_return(frozen, public_root, destination):
    frozen, public_root, destination = map(lambda p: Path(p).resolve(), (frozen, public_root, destination))
    if any(destination == p or destination.is_relative_to(p) for p in (frozen, public_root)):
        raise ValueError('Rollback output must be outside both source directories')
    marker = json.loads((public_root / MARKER).read_text())
    public_path = validate(public_root, public_root / 'public.sqlite3', marker['public_origin'], marker['mirror_origin'])
    identity = json.loads((frozen / 'identity.json').read_text())
    if identity.get('purpose') != 'public-freeze-snapshot':
        raise ValueError('Expected frozen commercial snapshot')
    frozen_path = frozen / 'snapshot.sqlite3'
    frozen_digest = _digest(frozen_path)
    commercial, public = _read(frozen_path), _read(public_path)
    try:
        batch = commercial.execute('SELECT t0 FROM pb_freeze_batches WHERE batch_id=?', (identity['batch'],)).fetchone()
        if batch is None or batch['t0'] != identity['t0']:
            raise ValueError('Frozen identity mismatch')
        public.execute('BEGIN')
        transfer = public.execute('SELECT source_digest FROM pb_pool_transfer WHERE id=1').fetchone()
        if transfer is None or transfer[0] != frozen_digest:
            raise ValueError('Public pool did not originate from this frozen snapshot')
        for table, condition in (
            ('pb_tasks', "state='running'"), ('slot_jobs', "state IN ('queued','running')"),
            ('jobs', "state IN ('queued','running')"),
            ('chrome_imports', "state NOT IN ('committed','cancelled','expired')")):
            if public.execute('SELECT 1 FROM '+table+' WHERE '+condition+' LIMIT 1').fetchone():
                raise ValueError('Public work must drain before rollback snapshot')
        rows = {table: [dict(r) for r in public.execute('SELECT * FROM '+table+' ORDER BY rowid')] for table in TABLES}
        owners = {r['account_id']: dict(r) for r in commercial.execute('SELECT * FROM accounts')}
        if set(owners) != {r['account_id'] for r in rows['accounts']}:
            raise ValueError('Account inventory changed; explicit mapping required')
        generation = public.execute('SELECT generation FROM slot_observation_sequence WHERE id=1').fetchone()[0]
        source_digest = hashlib.sha256(json.dumps([rows, generation], sort_keys=True).encode()).hexdigest()
    finally:
        commercial.close()
        public.close()
    inputs = {'frozen_digest': frozen_digest, 'public_pool_digest': source_digest}
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock = os.open(destination.with_name('.'+destination.name+'.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if destination.exists():
            receipt = json.loads((destination / 'receipt.json').read_text())
            if receipt['inputs'] != inputs or receipt['output_digest'] != _digest(destination / 'commercial.sqlite3'):
                raise ValueError('Rollback inputs or existing output changed; refusing overwrite')
            return receipt['result']
        with tempfile.TemporaryDirectory(prefix='.public-return-', dir=destination.parent) as temporary:
            output = Path(temporary) / 'commercial.sqlite3'
            output.touch(mode=0o600)
            src, dst = _read(frozen_path), sqlite3.connect(output)
            try:
                src.backup(dst)
            finally:
                src.close()
                dst.close()
            database = Db(output)
            try:
                database.migrate()
                def merge(c):
                    # Deleted/revoked credentials must not reappear from T0.
                    c.execute('DELETE FROM account_credentials')
                    c.execute('DELETE FROM account_health')
                    for table, records in rows.items():
                        for row in records:
                            row = dict(row)
                            if table == 'accounts':
                                # Business assignment never comes back from the public copy.
                                row.update({k: owners[row['account_id']][k] for k in ('exclusive_user', 'note', 'purpose', 'created_at')})
                            elif table == 'egress':
                                old = c.execute('SELECT note FROM egress WHERE egress_id=?', (row['egress_id'],)).fetchone()
                                if old: row['note'] = old[0]
                            names = list(row)
                            # UPDATE on conflict preserves foreign-key-linked customer rows.
                            c.execute('INSERT INTO '+table+' ('+','.join('"'+k+'"' for k in names)+') VALUES ('+
                                      ','.join('?' for _ in names)+') ON CONFLICT DO UPDATE SET '+
                                      ','.join('"'+k+'"=excluded."'+k+'"' for k in names), list(row.values()))
                    c.execute('UPDATE slot_observation_sequence SET generation=? WHERE id=1', (generation,))
                    if c.execute('PRAGMA foreign_key_check').fetchall():
                        raise ValueError('Rollback references failed')
                database.write_now(merge)
                database.read_now(lambda c: c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall())
            finally:
                database.close()
            with sqlite3.connect(output) as check:
                check.execute('PRAGMA journal_mode=DELETE')
                if check.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('Rollback integrity failed')
            result = dict(accounts=len(owners), source_modified=False, rights_resumed=False,
                          scheduler_started=False, public_content_copied=False)
            receipt = dict(inputs=inputs, output_digest=_digest(output), result=result)
            (Path(temporary) / 'receipt.json').write_text(json.dumps(receipt, sort_keys=True))
            for path in (output, Path(temporary) / 'receipt.json'):
                with path.open('rb') as handle: os.fsync(handle.fileno())
            os.rename(temporary, destination)
            parent_fd = os.open(destination.parent, os.O_RDONLY)
            try: os.fsync(parent_fd)
            finally: os.close(parent_fd)
            return result
    finally:
        os.close(lock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frozen', required=True)
    parser.add_argument('--public', required=True, dest='public_root')
    parser.add_argument('--destination', required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(prepare_return(args.frozen, args.public_root, args.destination), sort_keys=True))
    except (ValueError, OSError, KeyError, sqlite3.Error):
        parser.exit(1, 'Rollback preparation refused; verify source identity, drained work and output.\n')


if __name__ == '__main__':
    main()
