"""Host release barrier. Begin -> wait for zero -> seal -> deploy -> resume.

Only the matching release owner can alter a gate. No expiry, forced task release,
database restoration, or process restart. A failed release leaves the gate closed.
"""
import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path


def change(database, owner, action):
    marker=Path(database).with_name('deployment-drain.json')
    if not owner or len(owner)>80:
        raise ValueError('invalid_owner')
    with closing(sqlite3.connect(f'{Path(database).resolve().as_uri()}?mode=rw', uri=True, timeout=10)) as c:
        c.execute('BEGIN IMMEDIATE')
        state=json.loads(marker.read_text()) if marker.exists() else None
        running=c.execute("SELECT count(*) FROM pb_tasks WHERE state='running'").fetchone()[0]
        if action=='status':
            return {'gate':state, 'running_tasks':running}
        if state and state['owner']!=owner:
            raise ValueError('another_release_owns_gate')
        if action=='resume':
            if state:marker.unlink()
        else:
            if action=='seal' and (not state or running):
                raise ValueError('cannot_seal_while_tasks_running_or_gate_absent')
            phase='sealed' if action=='seal' else 'draining'
            if state and state['phase']=='sealed':phase='sealed'
            temp=marker.with_suffix('.tmp')
            with temp.open('w') as f:
                os.chmod(temp,0o600)
                json.dump({'owner':owner,'phase':phase},f);f.flush();os.fsync(f.fileno())
            temp.replace(marker)
        c.commit()
        return {'phase': 'open' if action=='resume' else phase, 'running_tasks':running}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['begin','status','seal','resume'])
    p.add_argument('--database',required=True)
    p.add_argument('--owner',required=True)
    a=p.parse_args()
    print(json.dumps(change(a.database,a.owner,a.action)))
