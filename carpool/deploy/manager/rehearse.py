#!/usr/bin/env python3
"""Opt-in isolated Docker drill. CI/network is a declared fixture, never production evidence.

Requires prebuilt images at two genuine source SHAs; creates empty synthetic state.
Runs only in a fresh /tmp/chatshare-manager-drill-* directory and unique project.
"""
import argparse
import json
import shutil
import sqlite3
from pathlib import Path

from chatshare_update import SHA, Manager, ReleaseError, install_service, parser


def drill(root, before, after):
    root=Path(root).resolve()
    if root.parent!=Path('/tmp') or not root.name.startswith('chatshare-manager-drill-') or root.exists():
        raise ValueError('fresh_isolated_tmp_root_required')
    if not SHA.fullmatch(before) or not SHA.fullmatch(after) or before==after:
        raise ValueError('two_distinct_source_shas_required')
    project=root.name
    class FixtureAPI:
        def latest(self):return 'v3.4.999998'
        def resolve(self,tag):return before if tag=='v3.4.999998' else after
        def evidence(self,sha):return {'verification':'synthetic-drill-only','sha':sha}
        def changes(self,a,b):return [] if a==b else ['carpool/carpool/public_web.py']
        def download(self,sha,path):raise ReleaseError('drill_requires_prebuilt_exact_images')
    manager=Manager(root,github=FixtureAPI())
    args=parser().parse_args(['install','--site-origin','https://drill-public.invalid',
        '--mirror-origin','https://drill-mirror.invalid','--runner-host','drill-runner.invalid',
        '--project',project,'--site-port','61432','--mirror-port','61431','--yes'])
    install_service(manager,args)
    with sqlite3.connect(manager.database) as db:
        db.execute('CREATE TABLE manager_drill_sentinel(value TEXT)')
        db.execute("INSERT INTO manager_drill_sentinel VALUES('before')")
    original=manager.state()
    manager.lifecycle('stop',['site','mirror'],0)
    assert all(manager.container(s)['State']['Status']=='exited' for s in ['site','mirror'])
    manager.lifecycle('start',['site','mirror'],0)
    manager.lifecycle('restart',['site','mirror'],0)
    backup=manager.backup('drill')
    with sqlite3.connect(Path(backup)/'public.sqlite3') as db:
        assert db.execute('SELECT value FROM manager_drill_sentinel').fetchone()[0]=='before'
    plan=manager.plan('v3.4.999999')
    assert plan['services']==['site']
    manager.update(plan,0)
    assert manager.state()['services']['site']['revision']==after
    assert manager.state()['services']['mirror']['image']==original['services']['mirror']['image']
    with sqlite3.connect(manager.database) as db:db.execute("INSERT INTO manager_drill_sentinel VALUES('after-update')")
    manager.rollback('v3.4.999999',['site'],0)
    assert manager.state()['services']['site']['image']==original['services']['site']['image']
    with sqlite3.connect(manager.database) as db:
        assert db.execute('SELECT value FROM manager_drill_sentinel ORDER BY rowid').fetchall()==[('before',),('after-update',)]
    # Only remove the empty, synthetic instance this invocation created.
    manager.command(manager.compose()+['down'])
    shutil.rmtree(root)
    return {'result':'passed','steps':['install','status','stop','start','restart','backup','site-update','site-rollback','current-data-preserved','cleanup'],
            'ci':'fixture only; authoritative GitHub authentication tested separately',
            'production':'untouched','before':before,'after':after}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',required=True);p.add_argument('--before',required=True);p.add_argument('--after',required=True)
    args=p.parse_args()
    print(json.dumps(drill(args.root,args.before,args.after),ensure_ascii=False))
