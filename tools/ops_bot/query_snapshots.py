"""Fixed non-secret projections for large operational datasets; host collector only."""
from contextlib import closing
from pathlib import Path
import json
import os
import sqlite3
import time
from tempfile import NamedTemporaryFile

PUBLIC='/home/ubuntu/chatshare-public-benefit/production/site-state/public.sqlite3'
COMMERCIAL='/opt/chatshare-commercial-production/state/mirror.sqlite3'
TASKS='task_id,lease_id,kind,state,started_at,finished_at,conversation_id'
LOGS='id,at,request_id,trace_id,event,status,duration_ms,error_class,account_id,slot_id'
SPEC={
 'commercial_pool_tasks':(COMMERCIAL,'pb_tasks',TASKS,''),
 'public_business_tasks':(PUBLIC,'pb_tasks',TASKS,''),
 'public_business_leases':(PUBLIC,'pb_leases','lease_id,account_id,tier,created_at,activity_at,released_at,release_reason',''),
 'public_business_legacy_audit':(PUBLIC,'audit_events','id,actor,action,target,created_at',''),
 'public_pool_legacy_audit':(PUBLIC,'audit_events','id,actor,action,target,created_at',''),
 'commercial_pool_logs':(COMMERCIAL+'.telemetry','log_events',LOGS,' ORDER BY at DESC,id DESC LIMIT 10000'),
 'public_business_logs':(PUBLIC+'.telemetry','log_events',LOGS,' ORDER BY at DESC,id DESC LIMIT 10000'),
}


def export(target=Path('/opt/hermes-ops/shared/query.sqlite3'),spec=SPEC):
    import query_mcp
    with NamedTemporaryFile(dir=target.parent,delete=False) as f:
        tmp=Path(f.name)
    try:
        with closing(sqlite3.connect(tmp)) as dst:
            dst.execute('CREATE TABLE snapshot_meta(name TEXT PRIMARY KEY,generated_at INTEGER,rows INTEGER,columns_json TEXT)')
            for alias,(path,table,columns,suffix) in spec.items():
                names=columns.split(',')
                if any(query_mcp.PRIVATE.search(col) for col in names):raise ValueError('secret_projection')
                with closing(sqlite3.connect('file:'+path+'?mode=ro',uri=True,timeout=5)) as src:
                    src.execute('PRAGMA query_only=ON')
                    started=time.monotonic()
                    src.set_progress_handler(lambda:time.monotonic()-started>15,10000)
                    cur=src.execute('SELECT '+columns+' FROM '+table+suffix)
                    dst.execute('CREATE TABLE "'+alias+'" ('+','.join('"'+c+'"' for c in names)+')')
                    insert='INSERT INTO "'+alias+'" VALUES ('+','.join('?' for _ in names)+')'
                    count=0
                    while rows:=cur.fetchmany(1000):
                        dst.executemany(insert,[[query_mcp.clean(v) for v in row] for row in rows])
                        count+=len(rows)
                        if count>1000000:raise ValueError('snapshot_capacity_exceeded')
                    dst.execute('INSERT INTO snapshot_meta VALUES (?,?,?,?)',(alias,int(time.time()),count,json.dumps(names)))
            dst.commit()
            assert dst.execute('PRAGMA quick_check').fetchone()[0]=='ok'
        tmp.chmod(0o644)
        os.replace(tmp,target)
    finally:tmp.unlink(missing_ok=True)
    return len(spec)


if __name__=='__main__':print('readonly_projections',export())
