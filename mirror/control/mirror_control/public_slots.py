"""Public fleet management. Secrets stay in the private DB, never in public views."""
import ipaddress
import json
import re
import secrets
from urllib.parse import quote, unquote, urlsplit

from . import audit
from . import slot_observability as snapshots
from .db import queue_audit

TIERS={'free','plus','pro'}
STATES={'provisioning','ready','maintenance','paused','failed','deleted'}

def parse_proxy(value):
    raw=str(value).strip()
    if len(raw)>4096 or any(c.isspace() for c in raw): raise ValueError('proxy_format')
    if '://' not in raw: raw='socks5h://'+raw
    try:
        p=urlsplit(raw);host=p.hostname;port=p.port
        if p.scheme not in ('socks5','socks5h') or not host or not port or p.path not in ('','/') or p.query or p.fragment: raise ValueError()
        if bool(p.username) != bool(p.password): raise ValueError()
        try:
            ip=ipaddress.ip_address(host)
            if not ip.is_global: raise ValueError()
        except ValueError:
            if ':' in host or re.fullmatch(r'[\d.]+',host): raise ValueError()
            if not re.fullmatch(r'(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?',host) or '.' not in host: raise ValueError()
        authority='['+host+']' if ':' in host else host
        auth=''
        if p.username:
            user,password=unquote(p.username),unquote(p.password)
            if any(ord(c)<32 for c in user+password) or not 1<=len(user.encode())<=255 or not 1<=len(password.encode())<=255: raise ValueError()
            auth=quote(user,safe='')+':'+quote(password,safe='')+'@'
        return 'socks5h://'+auth+authority+':'+str(port)
    except (ValueError,TypeError): raise ValueError('proxy_format') from None

def masked_proxy(value):
    try:
        p=urlsplit(value);return (p.hostname or '')+':'+str(p.port or '')
    except ValueError:return ''

def settings(name,tiers,exclusive):
    name=str(name).strip()
    if not 1<=len(name)<=80 or any(ord(c)<32 for c in name):raise ValueError('name_invalid')
    tiers=sorted(set(tiers))
    if not tiers or not set(tiers)<=TIERS:raise ValueError('tier_invalid')
    return name,json.dumps(tiers),int(bool(exclusive))

def get_on(c,sid):
    row=c.execute('SELECT * FROM public_slots WHERE slot_id=?',(sid,)).fetchone()
    if not row:raise ValueError('slot_missing')
    return dict(row)

def public(row):
    return {**{k:v for k,v in row.items() if k not in ('proxy_url','proxy_trusted')},'tiers':json.loads(row['tiers']),'proxy_address':masked_proxy(row['proxy_url'])}

def adopt_on(c,at):
    for s in c.execute('SELECT * FROM slot_snapshots').fetchall():
        e=c.execute('SELECT url FROM egress WHERE egress_id=?',(s['egress_id'],)).fetchone()
        c.execute("INSERT OR IGNORE INTO public_slots(slot_id,name,tiers,exclusive,source,state,revision,proxy_url,proxy_trusted,error,created_at,updated_at) VALUES (?,?,?,?,?,'ready',1,?,1,'',?,?)",(s['slot_id'],s['name'] or s['slot_id'],s['tiers'],int(json.loads(s['tiers'])==['pro']),'existing',e[0] if e else '',at,at))

def enqueue_on(c,sid,actor,key,action,payload,at):
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,100}',key):raise ValueError('request_invalid')
    old=c.execute('SELECT id,slot_id FROM public_slot_operations WHERE actor=? AND request_key=?',(actor,key)).fetchone()
    if old:
        if old['slot_id']!=sid:raise ValueError('request_invalid')
        return old['id']
    if c.execute("SELECT 1 FROM public_slot_operations WHERE slot_id=? AND state IN ('queued','running')",(sid,)).fetchone():raise ValueError('slot_busy')
    ref=secrets.token_hex(16)
    c.execute('INSERT INTO public_slot_operations(id,slot_id,actor,request_key,action,payload,created_at) VALUES (?,?,?,?,?,?,?)',(ref,sid,actor,key,action,json.dumps(payload),at))
    snapshots.enqueue_on(c,'slot.manage',ref,actor,at)
    audit.record_on(c,actor,'slot.manage',sid,action,at)
    return ref

def create_on(c,actor,key,name,tiers,exclusive,proxy,at,proxy_ref=""):
    old=c.execute('SELECT slot_id FROM public_slot_operations WHERE actor=? AND request_key=?',(actor,key)).fetchone()
    if old:return get_on(c,old[0])
    name,tiers,exclusive=settings(name,tiers,exclusive)
    trusted=0
    if proxy_ref:
        existing=c.execute("SELECT url FROM egress WHERE egress_id=? AND state='active'",(proxy_ref,)).fetchone()
        if not existing:raise ValueError('proxy_format')
        proxy=existing[0]
        # Authenticated inventory entries are direct exits, not legacy relays.
        if urlsplit(proxy).username:
            proxy=parse_proxy(proxy)
        else:
            trusted=1
    else:proxy=parse_proxy(proxy)
    sid='pb-slot-'+secrets.token_hex(8)
    c.execute('INSERT INTO public_slots(slot_id,name,tiers,exclusive,proxy_url,proxy_trusted,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',(sid,name,tiers,exclusive,proxy,trusted,at,at))
    enqueue_on(c,sid,actor,key,'create',{},at)
    return get_on(c,sid)

def busy_on(c,sid):
    return c.execute("SELECT COUNT(*) FROM chrome_imports WHERE slot_id=? AND state NOT IN ('committed','failed','expired','cancelled')",(sid,)).fetchone()[0]

def impact_on(c,sid):
    return dict(accounts=c.execute('SELECT COUNT(*) FROM accounts WHERE slot_id=?',(sid,)).fetchone()[0],
      seats=c.execute('SELECT COUNT(*) FROM pb_leases WHERE released_at IS NULL AND account_id IN (SELECT account_id FROM accounts WHERE slot_id=?)',(sid,)).fetchone()[0],
      tasks=c.execute("SELECT COUNT(*) FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE t.state='running' AND l.account_id IN (SELECT account_id FROM accounts WHERE slot_id=?)",(sid,)).fetchone()[0],imports=busy_on(c,sid))

def maintain_on(c,sid,at):
    c.execute("UPDATE pb_leases SET released_at=?,release_reason='admin_maintenance' WHERE released_at IS NULL AND account_id IN (SELECT account_id FROM accounts WHERE slot_id=?)",(at,sid))
    for a in c.execute('SELECT account_id,status FROM accounts WHERE slot_id=?',(sid,)).fetchall():
        c.execute('INSERT OR IGNORE INTO public_slot_paused_accounts VALUES (?,?,?)',(sid,a['account_id'],a['status']))
    c.execute("UPDATE accounts SET status='paused',serving_revision=serving_revision+1,revision=revision+1,updated_at=? WHERE slot_id=?",(at,sid))
    c.execute("UPDATE slot_snapshots SET schedulable=0,revision=revision+1 WHERE slot_id=?",(sid,))
    c.execute("UPDATE public_slots SET state='maintenance',revision=revision+1,updated_at=? WHERE slot_id=?",(at,sid))

def change_on(c,sid,actor,key,revision,action,form,at):
    old=c.execute('SELECT id FROM public_slot_operations WHERE actor=? AND request_key=?',(actor,key)).fetchone()
    if old:return old[0]
    row=get_on(c,sid)
    if row['revision']!=revision:raise ValueError('slot_changed')
    if row['state']=='deleted':raise ValueError('slot_deleted')
    if action not in ('settings','proxy','pause','resume','delete','probe','retry'):raise ValueError('action_invalid')
    if busy_on(c,sid):raise ValueError('import_busy')
    payload={}
    if action=='settings':
        name,tiers,exclusive=settings(form.get('name',''),form.get('tiers',[]),form.get('exclusive',False))
        if any(a[0] not in json.loads(tiers) for a in c.execute('SELECT tier FROM accounts WHERE slot_id=?',(sid,))):raise ValueError('tier_in_use')
        if exclusive and impact_on(c,sid)['accounts']>1:raise ValueError('exclusive_in_use')
        payload=dict(name=name,tiers=tiers,exclusive=exclusive)
    if action=='proxy':payload['proxy_url']=parse_proxy(form.get('proxy_url',''))
    if action in ('pause','proxy','delete') and form.get('confirmed')!='yes':raise ValueError('confirmation_required')
    if action=='resume' and impact_on(c,sid)['tasks']:raise ValueError('account_busy')
    if action=='delete' and any(impact_on(c,sid).values()):raise ValueError('slot_not_empty')
    if action in ('resume','delete') and row['state'] not in ('paused','failed'):raise ValueError('pause_first')
    if action in ('pause','proxy','delete') and impact_on(c,sid)['tasks']:
        raise ValueError('account_busy')
    ref=enqueue_on(c,sid,actor,key,action,payload,at)
    if action in ('pause','proxy','delete'):maintain_on(c,sid,at)
    return ref

def remove_account_on(c,sid,aid,actor,revision,at):
    row=c.execute('SELECT * FROM accounts WHERE account_id=? AND slot_id=?',(aid,sid)).fetchone()
    if not row or row['revision']!=revision:raise ValueError('account_changed')
    if row['status']=='active':raise ValueError('account_must_be_paused')
    if busy_on(c,sid):raise ValueError('import_busy')
    if c.execute("SELECT 1 FROM pb_tasks t JOIN pb_leases l USING(lease_id) WHERE l.account_id=? AND t.state='running'",(aid,)).fetchone():raise ValueError('account_busy')
    c.execute("UPDATE pb_leases SET released_at=?,release_reason='admin_removed' WHERE account_id=? AND released_at IS NULL",(at,aid))
    c.execute("UPDATE accounts SET status='off',slot_id='',slot_webchat_id='',slot_webchat='',slot_state='unverified',revision=revision+1,serving_revision=serving_revision+1 WHERE account_id=?",(aid,))
    c.execute('DELETE FROM public_slot_paused_accounts WHERE account_id=?',(aid,))
    audit.record_on(c,actor,'slot.account.remove',aid,sid,at)
    queue_audit(c,actor='admin:'+str(actor),action='account.switched',object_type='account',object_id=aid,
                detail={'from_slot':sid,'to_slot':'','op':'slot.account.remove'},at=at)
