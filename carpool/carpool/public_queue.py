"""Email notifications reserve capacity, never identify a visitor or their history."""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets

from . import clock, mail
from . import public_benefit as pb
from .errors import Denied, SoldOut

CONFIRM_TTL = 86400
WAIT_TTL = 7 * 86400
HOLD_TTL = 600
RETRY_SECONDS = 60


def capability(key, id, action):
    return id + '.' + hmac.new(key.encode(), f'public-queue:{action}:{id}'.encode(), hashlib.sha256).hexdigest()


def verify(key, token, action):
    if not re.fullmatch(r'[A-Za-z0-9_-]{32}\.[a-f0-9]{64}', token):
        raise Denied('预约链接无效或已失效。')
    id = token.split('.')[0]
    if not hmac.compare_digest(capability(key, id, action), token):
        raise Denied('预约链接无效或已失效。')
    return id


def rate_on(c, bucket, at, limit, window):
    c.execute('DELETE FROM pb_queue_rate WHERE started_at<?', (at-86400,))
    row = c.execute('SELECT * FROM pb_queue_rate WHERE bucket=?', (bucket,)).fetchone()
    if row and row['started_at'] > at-window and row['count'] >= limit:
        raise SoldOut('预约请求较多，请稍后再试。')
    if not row or row['started_at'] <= at-window:
        c.execute('INSERT OR REPLACE INTO pb_queue_rate VALUES (?,?,1)', (bucket,at))
    else:
        c.execute('UPDATE pb_queue_rate SET count=count+1 WHERE bucket=?', (bucket,))


def request_on(c, email, tier, source, key, at):
    email = email.strip().lower()
    if (tier not in ('plus','pro') or len(email)>254 or
            not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}", email)):
        raise Denied('请填写有效邮箱并选择 Plus 或 Pro。')
    reap_on(c,at)
    rate_on(c, 'ip:'+hmac.new(key.encode(),source.encode(),hashlib.sha256).hexdigest(), at, 10, 3600)
    # Same transaction as admission: archive only accepted submissions, including
    # idempotent repeats. Queue cleanup must never delete this independent row.
    c.execute("""INSERT INTO pb_email_archive
        (email,tier,first_submitted_at,last_submitted_at,notice_version)
        VALUES (?,?,?,?,'queue_and_service_v1')
        ON CONFLICT(email,tier) DO UPDATE SET
        last_submitted_at=excluded.last_submitted_at,
        notice_version=excluded.notice_version""",(email,tier,at,at))
    digest = hmac.new(key.encode(),email.encode(),hashlib.sha256).hexdigest()
    existing = c.execute("SELECT * FROM pb_queue WHERE email=? AND tier=? AND state IN ('pending','waiting','reserved')",(email,tier)).fetchone()
    if existing:
        if (existing['mail_kind'] and existing['mail_sent'] is None
                and existing['mail_attempts'] >= 5 and existing['mail_locked'] <= at):
            rate_on(c,'email:'+digest,at,3,86400)
            rate_on(c,'global',at,100,3600)
            c.execute('UPDATE pb_queue SET mail_attempts=0,mail_next=?,mail_locked=0 WHERE id=?',(at,existing['id']))
        return
    rate_on(c,'email:'+digest,at,3,86400)
    rate_on(c,'global',at,100,3600)
    c.execute("INSERT INTO pb_queue(id,email,tier,state,created_at,expires_at,mail_next) VALUES (?,?,?,'pending',?,?,?)",
              (secrets.token_urlsafe(24),email,tier,at,at+CONFIRM_TTL,at))


def reap_on(c,at):
    c.execute("UPDATE pb_queue SET state='expired',account_id=NULL,mail_kind='' WHERE state IN ('pending','waiting','reserved') AND expires_at<=?",(at,))
    c.execute("DELETE FROM pb_queue WHERE state IN ('expired','cancelled','claimed') AND expires_at<?",(at-86400,))


def confirm_on(c,id,at):
    reap_on(c,at)
    row=c.execute('SELECT * FROM pb_queue WHERE id=?',(id,)).fetchone()
    if not row or row['state'] not in ('pending','waiting','reserved'):
        raise Denied('预约链接已失效，请重新预约。')
    if row['state']=='pending':
        c.execute("UPDATE pb_queue SET state='waiting',confirmed_at=?,expires_at=?,mail_kind='',mail_attempts=0 WHERE id=?",(at,at+WAIT_TTL,id))
    c.execute('UPDATE pb_email_archive SET confirmed_at=COALESCE(confirmed_at,?) WHERE email=? AND tier=?',
              (at,row['email'],row['tier']))
    return row['tier']


def reserved_on(c,at):
    return dict(c.execute("SELECT account_id,count(*) FROM pb_queue WHERE state='reserved' AND expires_at>? GROUP BY account_id",(at,)))


def reserve_on(c,at, *, account_limit=pb.DEFAULT_ACCOUNT_LIMIT):
    from .public_drain import active_on
    if active_on(c):
        return
    reap_on(c,at)
    pb.sweep_on(c,at)
    occupied=dict(c.execute('SELECT account_id,count(*) FROM pb_leases WHERE released_at IS NULL GROUP BY account_id'))
    for aid,n in reserved_on(c,at).items(): occupied[aid]=occupied.get(aid,0)+n
    eligible=pb._eligible_on(c,at)
    pending=c.execute("SELECT count(*) FROM pb_queue WHERE state='reserved' AND mail_sent IS NULL").fetchone()[0]
    for row in c.execute("SELECT * FROM pb_queue WHERE state='waiting' AND mail_attempts<5 ORDER BY confirmed_at,created_at,rowid").fetchall():
        if pending >= 10:
            break
        candidates=[a for a in eligible if a['tier']==row['tier'] and occupied.get(a['account_id'],0)<pb.SEATS_PER_ACCOUNT]
        if not candidates: continue
        aid=pb.select_account_on(c,candidates,occupied,account_limit=account_limit)['account_id']
        c.execute("UPDATE pb_queue SET state='reserved',account_id=?,expires_at=?,mail_kind='ready',mail_attempts=0,mail_next=?,mail_locked=0,mail_sent=NULL WHERE id=?",(aid,row['confirmed_at']+WAIT_TTL,at,row['id']))
        occupied[aid]=occupied.get(aid,0)+1
        pending += 1


def claim_on(c,id,visitor,at):
    reap_on(c,at)
    row=c.execute('SELECT * FROM pb_queue WHERE id=?',(id,)).fetchone()
    if not row or row['state']!='reserved':
        raise Denied('保留席位已领取或已过期，请重新预约。')
    c.execute("UPDATE pb_queue SET state='claimed',claimed_at=?,mail_kind='' WHERE id=?",(at,id))
    held=c.execute('SELECT 1 FROM pb_leases WHERE visitor_hash=? AND tier=? AND released_at IS NULL',
                   (pb._digest(visitor),row['tier'])).fetchone()
    lease=pb.acquire_on(c,visitor,row['tier'],at,account_id='' if held else row['account_id'],_queue_claim=True)
    return pb.issue_on(c,visitor,lease.lease_id,at)


def cancel_on(c,id,at):
    c.execute("""UPDATE pb_email_archive SET last_cancelled_at=?
        WHERE (email,tier) IN (SELECT email,tier FROM pb_queue WHERE id=?
        AND state IN ('pending','waiting','reserved'))""",(at,id))
    c.execute("UPDATE pb_queue SET state='cancelled',account_id=NULL,mail_kind='',expires_at=? WHERE id=? AND state IN ('pending','waiting','reserved')",(at,id))


def take_mail_on(c,at):
    row=c.execute("SELECT * FROM pb_queue WHERE ((state='pending' AND mail_kind='confirm') OR (state='reserved' AND mail_kind='ready')) AND mail_sent IS NULL AND mail_attempts<5 AND mail_next<=? AND mail_locked<=? AND expires_at>? ORDER BY mail_next,rowid LIMIT 1",(at,at,at)).fetchone()
    if row:
        c.execute('UPDATE pb_queue SET mail_locked=?,mail_attempts=mail_attempts+1 WHERE id=?',(at+180,row['id']))
        return dict(row)


async def tick(db,origin,key,send=None, *, account_limit=pb.DEFAULT_ACCOUNT_LIMIT):
    send=send or mail.send
    await db.run(lambda c:reserve_on(c,clock.now(),account_limit=account_limit))
    for _ in range(10):
        await db.run(lambda c:reserve_on(c,clock.now(),account_limit=account_limit))
        row=await db.run(lambda c:take_mail_on(c,clock.now()))
        if not row: break
        action='confirm' if row['mail_kind']=='confirm' else 'claim'
        link=f'{origin}/queue#{action}/{capability(key,row["id"],action)}'
        cancel=f'{origin}/queue#cancel/{capability(key,row["id"],"cancel")}'
        if action=='confirm':
            subject='确认你的 Chat Share 席位预约'
            body=f'你申请了 {row["tier"].title()} 席位预约。请在24小时内打开并确认：\n{link}\n\n确认后按顺序排队，有空位时会通知。不是本人操作请忽略。\n取消预约：{cancel}'
        else:
            subject=f'Chat Share {row["tier"].title()} 席位已为你保留'
            body=f'已为你保留一个席位，请在10分钟内打开并领取：\n{link}\n\n保留窗口从发信服务器接受投递时开始；收件箱到达可能延迟。过期自动释放，请重新预约。\n邮箱不用于找回聊天历史，请使用原浏览器。\n取消预约：{cancel}'
        try:
            await send(row['email'],subject,body,message_id=f'<pbq-{row["id"]}-{action}@chatshare.tv>')
        except Exception:
            logging.getLogger(__name__).warning('public queue mail failed; exhausted=%s', row['mail_attempts'] + 1 >= 5)
            def failure(c):
                c.execute('UPDATE pb_queue SET mail_next=?,mail_locked=0 WHERE id=? AND mail_kind=?',
                    (clock.now()+RETRY_SECONDS,row['id'],row['mail_kind']))
                # Preserve confirmed queue order, release unsent capacity, await
                # explicit bounded retry. No false expiry or successful mail.
                c.execute("UPDATE pb_queue SET state='waiting',account_id=NULL WHERE id=? AND state='reserved' AND mail_attempts>=5 AND mail_sent IS NULL",(row['id'],))
            await db.run(failure)
        else:
            def accepted(c):
                now=clock.now()
                c.execute("UPDATE pb_queue SET mail_sent=?,mail_locked=0,expires_at=CASE WHEN state='reserved' THEN ? ELSE expires_at END WHERE id=? AND mail_kind=? AND state IN ('pending','reserved')",
                    (now,now+HOLD_TTL,row['id'],row['mail_kind']))
            await db.run(accepted)
