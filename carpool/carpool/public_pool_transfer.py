"""Prepare an empty public pool from a frozen, same-host commercial snapshot.

No scheduler is started and the source is never written. Run only on the
approved host: credentials remain in the private destination database. The
operator must fence the old worker before enabling the new worker.
"""
import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from .db import Db
from .public_environment import MARKER, validate
from .public_freeze_cli import _read

TABLES = ('egress', 'slot_snapshots', 'accounts', 'account_credentials', 'account_health')


def prepare(frozen, root):
    frozen, root = Path(frozen).resolve(), Path(root).resolve()
    try:
        snapshot = json.loads((frozen / 'identity.json').read_text())
        marker = json.loads((root / MARKER).read_text())
        if snapshot.get('purpose') != 'public-freeze-snapshot':
            raise ValueError('Expected frozen snapshot')
        target = validate(root, root / 'public.sqlite3', marker['public_origin'], marker['mirror_origin'])
    except (OSError, KeyError, json.JSONDecodeError):
        raise ValueError('Expected provisioned public target and frozen snapshot') from None
    if not target.is_file():
        raise ValueError('Public database must already be initialized')
    source = frozen / 'snapshot.sqlite3'
    if source == target or source.is_relative_to(root):
        raise ValueError('Source must be outside public state')
    # Immutable freeze snapshots use DELETE journaling, not a live database hash.
    src = _read(source)
    try:
        if src.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
            raise ValueError('Expected standalone snapshot')
        if src.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or src.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Source integrity failed')
        batch = src.execute('SELECT t0 FROM pb_freeze_batches WHERE batch_id=?', (snapshot['batch'],)).fetchone()
        if batch is None or batch['t0'] != snapshot['t0']:
            raise ValueError('Freeze identity mismatch')
        if src.execute("SELECT 1 FROM slot_jobs WHERE state IN ('queued','running') LIMIT 1").fetchone():
            raise ValueError('Source has unfinished slot work')
        if src.execute("SELECT 1 FROM chrome_imports WHERE state NOT IN ('committed','cancelled','expired') LIMIT 1").fetchone():
            raise ValueError('Source has unfinished Chrome imports')
        if src.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running') AND (kind LIKE 'slot.%' OR kind LIKE 'chrome.%' OR kind='fleet.batch') LIMIT 1").fetchone():
            raise ValueError('Source has unfinished pool work')
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        rows = {table: [dict(r) for r in src.execute('SELECT * FROM '+table)] for table in TABLES}
        # The sequence must remain ahead of copied observation generations.
        generation = src.execute('SELECT generation FROM slot_observation_sequence WHERE id=1').fetchone()[0]
    finally:
        src.close()
    result = dict(accounts=len(rows['accounts']), source_digest=digest, source_modified=False,
                  customer_rows_copied=0, scheduler_started=False)
    database = Db(target)
    try:
        def transfer(c):
            c.execute('CREATE TABLE IF NOT EXISTS pb_pool_transfer (id INTEGER PRIMARY KEY CHECK(id=1), source_digest TEXT NOT NULL, result_json TEXT NOT NULL)')
            previous = c.execute('SELECT * FROM pb_pool_transfer WHERE id=1').fetchone()
            if previous:
                if previous['source_digest'] != digest:
                    raise ValueError('A different pool snapshot was already prepared')
                return json.loads(previous['result_json'])
            for table in (*TABLES, 'users', 'orders', 'entitlements', 'conversations', 'pb_visitors', 'jobs', 'slot_jobs', 'chrome_imports'):
                if c.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone():
                    raise ValueError('Target must have no existing pool, customer, visitor or job data')
            for table, records in rows.items():
                columns = {r[1] for r in c.execute('PRAGMA table_info('+table+')')}
                for record in records:
                    if set(record) - columns:
                        raise ValueError('Target schema cannot preserve pool fields')
                    if table == 'accounts':
                        record = dict(record, exclusive_user=None, note='')
                    elif table == 'egress':
                        record = dict(record, note='')
                    names = list(record)
                    c.execute('INSERT INTO '+table+' ('+','.join('"'+k+'"' for k in names)+') VALUES ('+','.join('?' for _ in names)+')', list(record.values()))
            c.execute('UPDATE slot_observation_sequence SET generation=? WHERE id=1', (generation,))
            if c.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Transferred pool references failed')
            c.execute('INSERT INTO pb_pool_transfer VALUES (1,?,?)', (digest, json.dumps(result, sort_keys=True)))
            return result
        target.chmod(0o600)
        return database.write_now(transfer)
    finally:
        database.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frozen', required=True, help='snapshot-freeze directory, never a live source')
    parser.add_argument('--target', required=True, help='Provisioned empty public state directory')
    args = parser.parse_args()
    try:
        print(json.dumps(prepare(args.frozen, args.target), sort_keys=True))
    except (ValueError, OSError, sqlite3.Error, KeyError):
        # SQL errors and paths must not disclose credential-bearing values.
        parser.exit(1, 'Pool preparation refused; verify snapshot, empty target and schema.\n')


if __name__ == '__main__':
    main()
