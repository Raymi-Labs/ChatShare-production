"""Read-only source preview and isolated T0 freeze rehearsal.

This does not stop admission, transfer accounts, alter routes, or mutate the
source. A final cutover must quiesce the commercial service before snapshotting.
The snapshot contains private business data: keep it on the authorized host.
"""
import argparse
import fcntl
import json
import os
import sqlite3
from pathlib import Path

from .db import Db
from .public_freeze import freeze_on, preview_on, restore_on


def _read(source):
    connection = sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def snapshot_freeze(source, directory, batch, t0):
    source, directory = Path(source).resolve(), Path(directory).resolve()
    identity = dict(source=str(source), batch=batch, t0=t0, purpose='public-freeze-snapshot')
    if not batch or len(batch) > 80 or type(t0) is not int or t0 < 1:
        raise ValueError('Invalid batch or T0')
    if source == directory or directory in source.parents:
        raise ValueError('Source must be outside the snapshot directory')
    if not directory.exists():
        directory.mkdir(mode=0o700, parents=True)
        with (directory / 'identity.json').open('x') as handle:
            json.dump(identity, handle, sort_keys=True)
    if json.loads((directory / 'identity.json').read_text()) != identity:
        raise ValueError('Snapshot identity or T0 differs; refusing overwrite')
    lockfd = os.open(directory / '.lock', os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        target = directory / 'snapshot.sqlite3'
        if not target.exists():
            pending = directory / 'snapshot.pending'
            # A failed attempt may leave only this task-owned incomplete snapshot.
            if pending.exists():
                pending.unlink()
            pending.touch(mode=0o600)
            src, dst = _read(source), sqlite3.connect(pending)
            try:
                src.backup(dst)
                dst.execute('PRAGMA journal_mode=DELETE')
                if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('Snapshot integrity failed')
            finally:
                src.close()
                dst.close()
            database = Db(pending)
            try:
                database.migrate()
                database.write_now(lambda c: freeze_on(c, batch, t0))
                # Flush WAL into the self-contained snapshot before publishing.
                database.read_now(lambda c: c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall())
            finally:
                database.close()
            standalone = sqlite3.connect(pending)
            try:
                standalone.execute('PRAGMA journal_mode=DELETE')
            finally:
                standalone.close()
            with pending.open('rb') as handle:
                os.fsync(handle.fileno())
            os.replace(pending, target)
            directory_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        conn = _read(target)
        try:
            row = conn.execute('SELECT * FROM pb_freeze_batches WHERE batch_id=?', (batch,)).fetchone()
            if row is None or row['t0'] != t0 or conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('Frozen snapshot verification failed')
            if conn.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Frozen snapshot foreign keys failed')
            return {key: row[key] for key in ('t0', 'count', 'remaining_seconds', 'digest')}
        finally:
            conn.close()
    finally:
        os.close(lockfd)



def rehearse_restore(directory, resumed_at):
    """Restore only an ephemeral copy of a verified frozen snapshot."""
    import tempfile
    directory = Path(directory).resolve()
    marker = json.loads((directory / 'identity.json').read_text())
    if marker.get('purpose') != 'public-freeze-snapshot':
        raise ValueError('Expected a frozen snapshot directory')
    source = directory / 'snapshot.sqlite3'
    with tempfile.TemporaryDirectory(prefix='chatshare-restore-') as temporary:
        copied = Path(temporary) / 'rehearsal.sqlite3'
        copied.touch(mode=0o600)
        src, dst = _read(source), sqlite3.connect(copied)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        database = Db(copied)
        try:
            database.migrate()
            batch = database.read_now(lambda c: c.execute(
                'SELECT t0 FROM pb_freeze_batches WHERE batch_id=?', (marker['batch'],)).fetchone())
            if batch is None or batch['t0'] != marker['t0']:
                raise ValueError('Frozen snapshot identity mismatch')
            result = database.write_now(lambda c: restore_on(c, marker['batch'], resumed_at))
            if database.read_now(lambda c: c.execute('PRAGMA integrity_check').fetchone()[0]) != 'ok':
                raise ValueError('Rehearsal integrity failed')
            if database.read_now(lambda c: c.execute('PRAGMA foreign_key_check').fetchall()):
                raise ValueError('Rehearsal foreign keys failed')
            return dict(result, rehearsal=True, source_modified=False)
        finally:
            database.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('preview', 'snapshot-freeze', 'rehearse-restore'))
    parser.add_argument('--source', required=True)
    parser.add_argument('--t0', type=int, help='Explicit UTC Unix seconds')
    parser.add_argument('--resumed-at', type=int, help='Synthetic recovery UTC seconds; rehearsal only')
    parser.add_argument('--directory')
    parser.add_argument('--batch')
    args = parser.parse_args()
    if args.action == 'rehearse-restore':
        if args.resumed_at is None:
            parser.error('rehearse-restore requires --source frozen-directory and --resumed-at')
        print(json.dumps(rehearse_restore(args.source, args.resumed_at), sort_keys=True))
        return
    if args.t0 is None:
        parser.error('preview and snapshot-freeze require --t0')
    if args.action == 'preview':
        conn = _read(args.source)
        try:
            result = preview_on(conn, args.t0)
        finally:
            conn.close()
    else:
        if not args.directory or not args.batch:
            parser.error('snapshot-freeze requires --directory and --batch')
        result = snapshot_freeze(args.source, args.directory, args.batch, args.t0)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
