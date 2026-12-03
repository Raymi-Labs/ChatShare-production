"""Prepare or switch the installed daily report without sending a message."""
import argparse
import hashlib
import os
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

import action_digest
import report

LIVE = Path('/opt/chatshare-bot')
BASE = 'ac4f5be20808fb36b426d9ca4f5e208d28024dae1af18010819f7c32c77586fd'
SOURCE = Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def replace(path, contents):
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            os.fchmod(f.fileno(), 0o644)
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp,path)
        finally:
            tmp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('preview','enable','rollback'))
    args = parser.parse_args()
    if os.geteuid() != 0 or SOURCE.parent.parent.name != 'source':
        parser.error('run from the root-owned release archive')
    backup = SOURCE.parents[2]/'report.before.py'
    entry = LIVE/'report.py'
    module = LIVE/'action_digest.py'
    if args.action == 'preview':
        if digest(entry) != BASE or digest(LIVE/'contracts.py') != digest(SOURCE/'contracts.py'):
            raise RuntimeError('bot_identity_changed')
        root = action_digest.ROOT
        root.mkdir(mode=0o700, exist_ok=False)
        os.chown(root,0,10001)
        root.chmod(0o2750)
        data = action_digest.prepare(report, prepare_only=True)
        print('preview_saved', data['day'], 'categories', len(data['items']), 'unknown', len(data['unknown']))
        return
    state = subprocess.check_output(['systemctl','show','-p','ActiveState','--value',
                                     'chatshare-daily-report.service'], text=True).strip()
    if state != 'inactive':
        raise RuntimeError('daily_report_not_idle')
    if args.action == 'rollback':
        if digest(entry) != digest(SOURCE/'report.py') or digest(backup) != BASE:
            raise RuntimeError('bot_rollback_identity_changed')
        replace(entry,backup.read_bytes())
        print('report_rollback_verified', digest(entry)==BASE)
        return
    preview = action_digest.ROOT/'preview.json'
    if (digest(entry) != BASE or digest(LIVE/'contracts.py') != digest(SOURCE/'contracts.py')
            or module.exists() or backup.exists() or not preview.is_file()):
        raise RuntimeError('bot_identity_changed_or_no_preview')
    with backup.open('xb') as f:
        os.fchmod(f.fileno(),0o600)
        f.write(entry.read_bytes())
    replace(module,(SOURCE/'action_digest.py').read_bytes())
    replace(entry,(SOURCE/'report.py').read_bytes())
    print('report_enabled', digest(entry), digest(module))


if __name__ == '__main__':
    main()
