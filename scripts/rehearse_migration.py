#!/usr/bin/env python3
"""Offline rehearsal CLI; see docs/MIGRATION_REHEARSAL.md."""
import argparse
import json
import logging
import os
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description='演练本地 SQLite 副本迁移；永不迁移或恢复源数据库。')
    commands = parser.add_subparsers(dest='command', required=True)
    rehearse = commands.add_parser('rehearse', help='取得含 WAL 的私有快照并迁移副本两次')
    rehearse.add_argument('source')
    rehearse.add_argument('output_dir')
    rehearse.add_argument('--now', type=int)
    migrate = commands.add_parser('migrate', help='仅重新迁移已登记、没有外部新写入的候选副本')
    migrate.add_argument('candidate')
    migrate.add_argument('--now', type=int)
    digest = commands.add_parser('fingerprint', help='只读计算包括全部数据的摘要')
    digest.add_argument('database')
    restore = commands.add_parser('restore', help='仅在没有新写入时恢复已登记的离线候选')
    restore.add_argument('snapshot')
    restore.add_argument('candidate')
    restore.add_argument('--expected-fingerprint', required=True)
    args = parser.parse_args()
    for field in ('source','output_dir','candidate','database','snapshot'):
        if hasattr(args, field):
            setattr(args, field, str(Path(getattr(args, field)).absolute()))
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    os.environ['PYTHON_DOTENV_DISABLED'] = '1'
    # Existing configuration reads version.txt relative to cwd. No app startup,
    # globals hydration, background refresh, email or network code is invoked.
    os.chdir(root)
    logging.disable(logging.CRITICAL)
    from utils import migration_rehearsal as operation, store
    try:
        if args.command == 'rehearse':
            result = operation.rehearse(args.source, args.output_dir, now=args.now)
        elif args.command == 'migrate':
            result = operation.migrate_copy(args.candidate, now=args.now)
        elif args.command == 'fingerprint':
            result = {'fingerprint': operation.fingerprint(args.database)}
        else:
            result = operation.restore_snapshot(args.snapshot, args.candidate,
                                                  expected_fingerprint=args.expected_fingerprint)
    except (ValueError, OSError, store.StoreError):
        # Never print an exception containing a legacy DB value or path detail.
        print(json.dumps({'status':'error','code':'offline_operation_refused'}))
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if result.get('status','ready') in ('ready','migrated','restored') else 2


if __name__ == '__main__':
    raise SystemExit(main())
