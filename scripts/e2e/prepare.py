"""Inspect canonical A/B grants; optionally establish their FIRST shared Free binding.

Run locally. Executes the installed server code over existing SSH; sends only the
canonical emails, never their passwords. Never replaces an existing Free mount.
"""
import argparse
import json
from pathlib import Path
import subprocess

p=argparse.ArgumentParser()
p.add_argument('--prepare-free',action='store_true')
p.add_argument('--host',default='root@198.12.92.210')
p.add_argument('--key',default=str(Path.home()/'.ssh/chatshare_deploy'))
p.add_argument('--accounts',default=str(Path.home()/'.chatshare-ops/session-isolation/accounts.json'))
a=p.parse_args()
actors=json.loads(Path(a.accounts).read_text())
assert len(actors)==2 and sorted(x['label'] for x in actors)==['A','B']
code='''import json,time
from contextlib import closing
from dataclasses import asdict
from utils import store,test_access,free_access
import utils.antiban
actors=ACTOR_INPUT
prepare=PREPARE_INPUT
now=int(time.time())
with store._WRITE_LOCK,closing(store._connect()) as conn:
 conn.execute('BEGIN IMMEDIATE' if prepare else 'BEGIN')
 users=[]
 for actor in actors:
  row=conn.execute('SELECT user_id,status FROM user_auth WHERE email=?',(actor['email'],)).fetchone()
  assert row and row[1]=='active', 'Canonical actor missing/inactive: '+actor['label']
  users.append((actor['label'],row[0]))
 before=conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0]
 grants={tier:[test_access.read(conn,uid,'test:'+tier) for _,uid in users] for tier in ('plus','pro')}
 for tier,values in grants.items():
  assert all(g and g.enabled for g in values),'Missing test grants: '+tier
  assert len(set(g.account_id for g in values))==1,'Different upstream test accounts: '+tier
 free=[free_access.read(conn,uid) for _,uid in users]
 if prepare and not any(free):
  # This is a first binding, not a migration of a user's existing chat history.
  first=free_access.live(conn,users[0][1],now,new_entry=True)
  assert first,'No healthy Free supply'
  conn.execute('INSERT INTO meta(key,value) VALUES(?,?)',
    (free_access.PREFIX+users[1][1],json.dumps(asdict(first))))
  assert free_access.live(conn,users[1][1],now,new_entry=True).account_id==first.account_id
 elif prepare:
  assert all(free) and free[0].account_id==free[1].account_id,'Existing Free bindings differ; preserve and inspect, never overwrite'
 free=[free_access.read(conn,uid) for _,uid in users]
 assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0]==before
 output={'actors':[label for label,_ in users],'same_upstream':{tier:True for tier in grants},
         'free_bound':all(free),'free_same_upstream':bool(all(free) and free[0].account_id==free[1].account_id),
         'formal_seats_unchanged':True}
 if prepare:conn.commit()
 print(json.dumps(output))
'''.replace('ACTOR_INPUT',repr([{'label':u['label'],'email':u['email']} for u in actors])).replace('PREPARE_INPUT',repr(a.prepare_free))
r=subprocess.run(['ssh','-i',a.key,'-o','BatchMode=yes','-o','ConnectTimeout=15',a.host,'docker exec -i chat-mirror python -'],input=code,text=True,capture_output=True)
if r.returncode:
    # Keep complete stderr in private task evidence if diagnosis is needed.
    raise SystemExit('Preflight failed: '+r.stderr[-1500:])
print(r.stdout.strip())
