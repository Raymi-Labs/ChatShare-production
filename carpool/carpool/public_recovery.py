"""Bounded local tracking; abandonment never asserts an upstream terminal state."""
import json

from .errors import Denied

TTL = {'chat': 900, 'upload': 1800, 'research': 7200}
REASONS = {'not_found','rate_limited','auth_unavailable','network_unavailable',
           'unproven','ownership_unavailable','account_unavailable','progress'}


def snapshot_on(c, boot, active, at):
    """Called by the single exclusive mirror AFTER collecting all live task IDs.

    No server timer may release based on a missing heartbeat. A completed new
    snapshot proves absence; fresh admissions get a race grace period. Old boot
    snapshots are fenced. New deployment starts a full recovery window for legacy
    rows rather than releasing the fleet at once.
    """
    if boot < 1 or boot > at or len(active)>10000 or any(not isinstance(v,str) or not 1<=len(v)<=128 for v in active):
        raise Denied('执行快照无效。')
    old=c.execute('SELECT boot_at FROM pb_execution_observer WHERE id=1').fetchone()
    if old and boot<old[0]:raise Denied('执行世代已过期。')
    c.execute('INSERT INTO pb_execution_observer VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET boot_at=excluded.boot_at,seen_at=excluded.seen_at',(boot,at))
    live=set(active);released=0
    rows=c.execute("SELECT * FROM pb_tasks WHERE state='running' ORDER BY started_at,task_id").fetchall()
    for task in rows:
        key=task['task_id']
        if key in live:
            # Only local executing tasks may clear lost status. Historical 200,
            # repeated in_progress, and worker/browser heartbeats cannot do this.
            c.execute("DELETE FROM pb_task_recovery WHERE task_id=? AND released_at IS NULL",(key,))
            continue
        if task['started_at']>at-120:continue
        c.execute('INSERT OR IGNORE INTO pb_task_recovery(task_id,lost_at,deadline_at,last_checked_at) VALUES (?,?,?,?)',
                  (key,at,at+TTL[task['kind']],at))
        row=c.execute('SELECT * FROM pb_task_recovery WHERE task_id=?',(key,)).fetchone()
        # Research upgraded after the first observation must receive its full
        # classification window; never accidentally apply the chat deadline.
        deadline=max(row['deadline_at'],row['lost_at']+TTL[task['kind']])
        c.execute('UPDATE pb_task_recovery SET deadline_at=? WHERE task_id=?',(deadline,key))
        if deadline>at or released>=5:continue
        changed=c.execute("UPDATE pb_tasks SET state='cancelled',finished_at=? WHERE task_id=? AND state='running'",(at,key)).rowcount
        if not changed:continue
        c.execute("UPDATE pb_task_recovery SET outcome='abandoned_unknown',released_at=? WHERE task_id=?",(at,key))
        # Keep the visitor's ordinary idle grace after local abandonment.
        c.execute('UPDATE pb_leases SET activity_at=MAX(activity_at,?) WHERE lease_id=?',(at,task['lease_id']))
        c.execute('INSERT INTO audit_events(actor,action,target,detail,created_at) VALUES (?,?,?,?,?)',
            ('mirror-recovery','public.task.abandon',key,json.dumps({'upstream':'unknown','reason':row['reason'],'lost_at':row['lost_at'],'deadline_at':deadline,'boot_at':boot}),at))
        released+=1
    return {'released':released}


def observe_on(c, task_id, lease_id, reason, progress_key, at):
    if reason not in REASONS or len(progress_key)>64:raise Denied('恢复证据无效。')
    task=c.execute('SELECT * FROM pb_tasks WHERE task_id=? AND lease_id=?',(task_id,lease_id)).fetchone()
    if not task or task['state']!='running':return False
    row=c.execute('SELECT * FROM pb_task_recovery WHERE task_id=?',(task_id,)).fetchone()
    if not row:return False
    if reason=='progress' and progress_key and progress_key!=row['progress_key']:
        # First fingerprint is a baseline, not evidence of fresh progress.
        if row['progress_key']:
            c.execute('UPDATE pb_task_recovery SET lost_at=?,deadline_at=? WHERE task_id=?',(at,at+TTL[task['kind']],task_id))
        c.execute('UPDATE pb_task_recovery SET progress_key=? WHERE task_id=?',(progress_key,task_id))
    if reason=='not_found':
        first=row['first_404_at'] or at
        count=row['attempts_404']+int(at-row['last_checked_at']>=60 or row['attempts_404']==0)
        c.execute('UPDATE pb_task_recovery SET attempts_404=?,first_404_at=?,read_paused=? WHERE task_id=?',
                  (count,first,int(count>=3 and at-first>=900),task_id))
    elif reason=='progress':
        c.execute('UPDATE pb_task_recovery SET attempts_404=0,first_404_at=0,read_paused=0 WHERE task_id=?',(task_id,))
    c.execute('UPDATE pb_task_recovery SET reason=?,last_checked_at=? WHERE task_id=?',(reason,at,task_id))
    return True


def notice_on(c, lease_id):
    unknown=c.execute("SELECT COUNT(*) FROM pb_task_recovery r JOIN pb_tasks t USING(task_id) WHERE t.lease_id=? AND r.outcome='abandoned_unknown'",(lease_id,)).fetchone()[0]
    lost=c.execute("SELECT COUNT(*) FROM pb_task_recovery r JOIN pb_tasks t USING(task_id) WHERE t.lease_id=? AND t.state='running'",(lease_id,)).fetchone()[0]
    return 'abandoned' if unknown else ('checking' if lost else '')
