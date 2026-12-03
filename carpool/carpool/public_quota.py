"""Public seat time, in server-clock seconds. Mutations run inside the seat transaction."""
from . import public_benefit as pb
from .db import queue_audit
from .errors import Denied

HOURS = 18000
WEEK = 604800
MINIMUM = 300
TAIL = 120
TIERS = ('free', 'plus', 'pro')


def _profile(c, visitor):
    return c.execute('SELECT * FROM pb_quota_profiles WHERE visitor_hash=?',(visitor,)).fetchone()


def _new_until(profile, at, epoch, *, estimate=False):
    if not profile or not epoch <= profile['registered_at'] <= at:
        return 0
    start=profile['first_entered_at']
    if start is None:
        if not estimate or at >= profile['registered_at']+14*86400:
            return 0
        start=at
    if start >= profile['registered_at']+14*86400:
        return 0
    return start+WEEK if at < start+WEEK else 0


def snapshot(c, visitor, at, epoch, *, recovery=False):
    profile=_profile(c,visitor)
    rows=c.execute("""SELECT l.tier,q.started_at,min(coalesce(l.released_at,?),q.deadline,?) AS ended
      FROM pb_quota_leases q JOIN pb_leases l USING(lease_id)
      WHERE q.visitor_hash=? AND q.started_at IS NOT NULL AND q.refunded=0
      AND coalesce(l.released_at,?)>? AND q.deadline>?""",
      (at,at,visitor,at,at-WEEK,at-WEEK)).fetchall()
    def used(now, window, tier=None):
        return sum(max(0,row['ended']-max(row['started_at'],now-window))
                                             for row in rows if tier is None or row['tier']==tier)
    def budget(now,tier):
        until=_new_until(profile,now,epoch,estimate=True)
        # 新用户首7天: 单次45 / 5h 90 / 7d 270；老用户: 单次30 / 5h 60 / 7d 180
        single,short,long,pro_short,pro_long=(45,90,270,40,135) if until else (30,60,180,25,90)
        short=max(0,short*60-used(now,HOURS))
        long=max(0,long*60-used(now,WEEK))
        ps=max(0,pro_short*60-used(now,HOURS,'pro'))
        pl=max(0,pro_long*60-used(now,WEEK,'pro'))
        limit=min(single*60,short,long,ps if tier=='pro' else short,pl if tier=='pro' else long)
        return dict(seconds=min(limit,until-now) if until else limit,short=short,long=long,
                    pro_short=ps,pro_long=pl,new_until=until)
    result={}
    for tier in TIERS:
        item=budget(at,tier)
        if recovery and item['seconds']<MINIMUM:
            # Usage only rolls out between policy transitions. The newcomer
            # cutoff may lower the budget, so search each monotonic span.
            until=item['new_until']
            spans=[(at+1,at+WEEK)]
            if until:
                spans=[(at+1,until-MINIMUM),(until,at+WEEK)]
            for lo,hi in spans:
                if hi<lo or budget(hi,tier)['seconds']<MINIMUM:
                    continue
                while lo<hi:
                    mid=(lo+hi)//2
                    if budget(mid,tier)['seconds']>=MINIMUM:hi=mid
                    else:lo=mid+1
                item['recover_at']=lo
                break
        result[tier]=item
    return result


def visitor_hash_for_subject(c, subject: str) -> str | None:
    """通过 subject 找 visitor_hash，用于 quota 聚合。"""
    row = c.execute(
        "SELECT visitor_hash FROM pb_signin_accounts WHERE subject=?", (subject,)
    ).fetchone()
    return row['visitor_hash'] if row else None


def ensure_entry(c, visitor, tier, account, at, epoch):
    held=c.execute('SELECT * FROM pb_leases WHERE visitor_hash=? AND released_at IS NULL',(visitor,)).fetchall()
    if any(row['account_id']!=account for row in held):
        raise Denied('请先释放当前席位；公益站每个账号同时最多占用一个席位。')
    if held:
        return
    if snapshot(c,visitor,at,epoch)[tier]['seconds']<MINIMUM:
        raise Denied('个人额度不足 5 分钟，请返回目录查看恢复时间。')
    abandoned=c.execute("""SELECT COUNT(*) FROM pb_quota_leases q JOIN pb_leases l USING(lease_id)
        WHERE q.visitor_hash=? AND q.started_at IS NULL AND l.created_at>?""",(visitor,at-300)).fetchone()[0]
    if abandoned>=3:
        raise Denied('最近多次领席未进入，请稍后再试。未进入的预留不扣额度。')


def reserve_on(c, lease, visitor, at):
    c.execute('INSERT OR IGNORE INTO pb_quota_leases(lease_id,visitor_hash,reserved_until) VALUES (?,?,?)',(lease,visitor,at+60))


def ticket_live(c,ticket,at):
    return c.execute("""SELECT q.* FROM pb_quota_leases q JOIN pb_tickets t USING(lease_id)
        JOIN pb_leases l USING(lease_id) WHERE t.ticket_hash=? AND l.released_at IS NULL
        AND q.started_at IS NOT NULL AND q.deadline>?""",(pb._digest(ticket),at)).fetchone()


def activity(c,ticket,at,epoch):
    row=ticket_live(c,ticket,at)
    tier=c.execute('SELECT tier FROM pb_leases WHERE lease_id=?',(row['lease_id'],)).fetchone()[0]
    item=snapshot(c,row['visitor_hash'],at,epoch,recovery=True)[tier]
    return {**item,'tier':tier,'seconds':row['deadline']-at}


def document_on(c,ticket,success,at):
    row=ticket_live(c,ticket,at)
    if not row:return False
    lease=row['lease_id']
    if success and not row['document_ok']:
        c.execute('UPDATE pb_quota_leases SET document_ok=1 WHERE lease_id=?',(lease,))
    elif (not success and not row['document_ok'] and at-row['started_at']<=60 and not c.execute(
            'SELECT 1 FROM pb_tasks WHERE lease_id=?',(lease,)).fetchone()):
        _release(c,lease,at,'entry_failed')
        c.execute('UPDATE pb_quota_leases SET refunded=1 WHERE lease_id=?',(lease,))
        c.execute("""UPDATE pb_quota_profiles SET first_entered_at=NULL WHERE visitor_hash=? AND first_entered_at=?
            AND NOT EXISTS (SELECT 1 FROM pb_quota_leases WHERE visitor_hash=? AND started_at IS NOT NULL AND refunded=0)""",
            (row['visitor_hash'],row['started_at'],row['visitor_hash']))
    return True


def start_on(c, ticket, at, epoch):
    row=pb._grant_row(c,ticket)
    if row is None:raise Denied('进入链接失效，请返回目录。')
    q=c.execute('SELECT * FROM pb_quota_leases WHERE lease_id=?',(row['lease_id'],)).fetchone()
    if not q:raise Denied('请重新从公益目录进入。')
    if q['started_at'] is not None:
        if q['deadline']<=at:raise Denied('本次公益使用时间已结束。')
        return
    if q['reserved_until']<=at:raise Denied('预留已过期，请重新进入。')
    allowed=snapshot(c,q['visitor_hash'],at,epoch)[row['tier']]['seconds']
    if pb._external(row):
        allowed=min(allowed,(row['shared_expires_at'] or 0)-at)
    if allowed<MINIMUM:raise Denied('个人额度不足 5 分钟。')
    c.execute('UPDATE pb_quota_profiles SET first_entered_at=coalesce(first_entered_at,?) WHERE visitor_hash=?',
              (at,q['visitor_hash']))
    c.execute('UPDATE pb_quota_leases SET started_at=?,deadline=? WHERE lease_id=?',(at,at+allowed,row['lease_id']))
    c.execute('UPDATE pb_leases SET activity_at=? WHERE lease_id=?',(at,row['lease_id']))
    queue_audit(c,actor='public-quota',action='admin.action',object_type='lease',object_id=row['lease_id'],
                detail={'operation':'quota.started','policy':'v1','deadline':at+allowed},at=at)


def sweep(c, at, epoch):
    # Existing authenticated leases start counting at activation, not history.
    # Preserve at most one old lease and prefer the most recently used one.
    rows=c.execute("""SELECT l.* FROM pb_leases l JOIN pb_signin_accounts a USING(visitor_hash)
       LEFT JOIN pb_quota_leases q USING(lease_id)
       WHERE l.released_at IS NULL AND q.lease_id IS NULL
       ORDER BY l.activity_at DESC,l.lease_id""").fetchall()
    for row in rows:
        visitor=row['visitor_hash']
        active=c.execute("""SELECT 1 FROM pb_quota_leases q JOIN pb_leases l USING(lease_id)
           WHERE q.visitor_hash=? AND l.released_at IS NULL""",(visitor,)).fetchone()
        if active:
            _release(c,row['lease_id'],at,'quota_concurrent')
        else:
            started=max(epoch,row['created_at'])
            deadline=started+(1500 if row['tier']=='pro' else 1800)
            if pb._external(row) and row['shared_expires_at'] is not None:
                deadline=min(deadline,row['shared_expires_at'])
            c.execute('INSERT INTO pb_quota_leases(lease_id,visitor_hash,reserved_until,started_at,deadline,document_ok) VALUES (?,?,?,?,?,1)',
                      (row['lease_id'],visitor,min(started,deadline),started,deadline))
    for lease,started,deadline in c.execute("""SELECT q.lease_id,q.started_at,q.deadline
        FROM pb_quota_leases q JOIN pb_leases l USING(lease_id) WHERE l.released_at IS NULL AND
        ((q.started_at IS NULL AND q.reserved_until<=?) OR q.deadline<=?)""",(at,at)).fetchall():
        _release(c,lease,deadline if started is not None else at,'quota_expired' if started is not None else 'entry_timeout')


def _release(c,lease,at,reason):
    c.execute('UPDATE pb_leases SET released_at=?,release_reason=? WHERE lease_id=?',(at,reason,lease))
    for (task,) in c.execute("SELECT task_id FROM pb_tasks WHERE lease_id=? AND state='running'",(lease,)).fetchall():
        pb.finish_task_on(c,lease,task,'cancelled',at)
    c.execute("""UPDATE pb_task_recovery SET outcome='admin_cancelled',released_at=?,reason='unproven'
       WHERE task_id IN (SELECT task_id FROM pb_tasks WHERE lease_id=?) AND released_at IS NULL""",(at,lease))
    queue_audit(c,actor='public-quota',action='seat.released',object_type='lease',object_id=lease,
                detail={'reason':reason,'policy':'v1','upstream_terminal':'unknown'},at=at)


def expire_borrowed_on(c, at):
    """Close locally even with a running task or when personal quotas are off."""
    for lease, deadline in c.execute("""SELECT lease_id,shared_expires_at FROM pb_leases
        WHERE external=1 AND released_at IS NULL AND shared_expires_at<=?""",(at,)).fetchall():
        _release(c,lease,deadline,'shared_expired')
