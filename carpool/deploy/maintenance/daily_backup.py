"""Run in the production site container; only verified daily snapshots are pruned."""
import fcntl
import json
import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from carpool import backup

SOURCE = Path('/public-state/public.sqlite3')
DEST = Path('/public-state/daily-backups')

def run(source=SOURCE, dest=DEST, keep=14):
    if not source.is_file():
        raise RuntimeError('production_database_missing')
    os.umask(0o077)
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (dest / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        made = backup.backup_to(source, dest, keep=0)
        ok, _ = backup.drill(source, dest)
        if not ok:
            raise RuntimeError('backup_drill_failed')
        # Actually restore to a separate directory, without WAL or live DB access.
        with tempfile.TemporaryDirectory(dir=dest, prefix='.restore-') as tmp:
            restored = Path(tmp) / made.name
            shutil.copyfile(made, restored)
            shutil.copyfile(made.with_suffix('.manifest.json'), restored.with_suffix('.manifest.json'))
            ok, _ = backup.drill(source, tmp)
            if not ok:
                raise RuntimeError('isolated_restore_failed')
            with sqlite3.connect(f'file:{restored}?mode=ro', uri=True) as c:
                for table in ('accounts', 'pb_leases', 'pb_tasks', 'pb_feedback', 'pb_feedback_images'):
                    c.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
        good=[]
        for p in sorted(dest.glob('carpool-*.db')):
            if re.fullmatch(r'carpool-\d{8}-\d{6}\.db', p.name) and not p.is_symlink():
                receipt=p.with_suffix('.verified.json')
                if receipt.exists() and not receipt.is_symlink():
                    good.append(p)
        made.with_suffix('.verified.json').write_text(json.dumps({'sha256':backup._digest(made),'restore_verified':True}))
        good = sorted(set(good + [made]))
        for p in good[:-keep]:
            for q in (p,p.with_suffix('.manifest.json'),p.with_suffix('.verified.json')):
                q.unlink()
        print(json.dumps({'result':'backup_and_restore_verified','snapshot':made.name,'bytes':made.stat().st_size,'retention':keep}))

if __name__ == '__main__':
    run()
