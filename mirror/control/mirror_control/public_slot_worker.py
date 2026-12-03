"""Existing worker's management lane; host execution is constrained and authenticated."""
import ipaddress
import json
import re
import socket
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import chrome_transport, clock, slot_egress
from . import public_slots as slots
from . import slot_observability as snapshots


def claim_create_on(conn, ref, at):
    """Claim only a new, empty, direct-proxy slot by exact operation ID."""
    op = conn.execute(
        "SELECT o.slot_id,o.action,o.state,s.source,s.state AS slot_state,"
        " s.proxy_trusted,s.proxy_url FROM public_slot_operations o"
        " JOIN public_slots s USING(slot_id) WHERE o.id=?", (ref,),
    ).fetchone()
    if (not op or op['action'] != 'create' or op['state'] != 'queued'
            or op['slot_state'] != 'provisioning' or op['source'] != 'managed'
            or not re.fullmatch(r'pb-slot-[a-f0-9]{16}', op['slot_id'])
            or op['proxy_trusted'] or not urlsplit(op['proxy_url']).username
            or conn.execute('SELECT 1 FROM accounts WHERE slot_id=?', (op['slot_id'],)).fetchone()):
        raise ValueError('new_empty_slot_required')
    return snapshots.claim_on(conn, at, kinds=('slot.manage',), ref=ref)


def pin_proxy(value):
    value=slots.parse_proxy(value);p=urlsplit(value)
    answers=socket.getaddrinfo(p.hostname,p.port,type=socket.SOCK_STREAM)
    addresses=sorted({r[4][0] for r in answers},key=lambda x:(':' in x,x))
    if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):raise ValueError('proxy_address_forbidden')
    ip=addresses[0];host='['+ip+']' if ':' in ip else ip
    auth=p.netloc.rsplit('@',1)[0]+'@' if '@' in p.netloc else ''
    return urlunsplit(('socks5h',auth+host+':'+str(p.port),'','',''))


def control(config,action,row,observation=None):
    from .private_endpoint import allowed
    cfg=config.get('slot_controller',{})
    if not allowed(cfg.get('base_url',''),cfg.get('bridge_host','')) or not cfg.get('api_key'):raise ValueError('controller_not_configured')
    payload={'action':action,'slot_id':row['slot_id'],'source':row['source'],'tiers':json.loads(row['tiers']),
             'timezone':(observation or {}).get('timezone',''),'proxy_id':row.get('proxy_id','public-'+row['slot_id']),
             'preserve_upstream':bool(row.get('proxy_trusted')),
             'trusted_proxy_url':row['proxy_url'] if row.get('proxy_trusted') else ''}
    with httpx.Client(trust_env=False,timeout=90,follow_redirects=False) as client:
        r=client.post(cfg['base_url'].rstrip('/')+'/slots',headers={'Authorization':'Bearer '+cfg['api_key']},json=payload)
    if r.status_code!=200:raise ValueError('controller_failed')
    data=r.json()
    if not isinstance(data,dict):raise ValueError('controller_failed')
    return data


def publish_snapshot(c,row,observation,ready,at):
    sid=row['slot_id'];p=urlsplit(row['proxy_url'])
    proxy={'id':row.get('proxy_id','public-'+sid),'host':p.hostname,'port':p.port,'scheme':'socks5h',
           'exit_ip':observation['exit_ip'],'timezone':observation['timezone']}
    members=[{'id':r[0],'concurrency':1,'weight':1} for r in c.execute('SELECT profile_id FROM public_chrome_profiles WHERE slot_id=?',(sid,))]
    for r in c.execute("SELECT slot_webchat_id FROM accounts WHERE slot_id=? AND slot_webchat_id<>''",(sid,)):
        if r[0] not in {x['id'] for x in members}:members.append({'id':r[0],'concurrency':1,'weight':1})
    data=snapshots.normalize({'id':sid,'name':row['name'],'status':'running' if ready else 'paused','schedulable':ready,
        'timezone':observation['timezone'],'policy':{'maxConcurrency':10,'weight':1}},proxy=proxy,members=members)
    old=c.execute('SELECT * FROM slot_snapshots WHERE slot_id=?',(sid,)).fetchone()
    old_route=c.execute('SELECT url FROM egress WHERE egress_id=?',(old['egress_id'],)).fetchone() if old else None
    if old_route and old_route[0]==row['proxy_url']:
        for key in ('proxy_id','proxy_host','proxy_port','proxy_scheme'):data[key]=old[key]
    eid,_,_,_=slot_egress._save(c,sid,proxy,data,at,relay=row['proxy_url'],approved=True)
    snapshots.save_on(c,data,at,egress_id=eid,tiers=json.loads(row['tiers']),chrome_ready=ready)
    return eid


def execute(db,config,job,ref):
    from .chrome_worker import probe_egress
    def begin(c):
        snapshots.guard_on(c,job)
        op=c.execute('SELECT * FROM public_slot_operations WHERE id=?',(ref,)).fetchone()
        if not op:raise ValueError('operation_missing')
        c.execute("UPDATE public_slot_operations SET state='running' WHERE id=? AND state='queued'",(ref,))
        return dict(op),slots.get_on(c,op['slot_id'])
    op,row=db.write_now(begin)
    if op['state']=='done':return
    action=op['action'];payload=json.loads(op['payload']);sid=row['slot_id']
    prior=db.read_now(lambda c:c.execute('SELECT proxy_id FROM slot_snapshots WHERE slot_id=?',(sid,)).fetchone())
    if prior and action!='proxy':row['proxy_id']=prior[0]
    try:
        if config.get('managed_only') is True and (row['source']!='managed' or row.get('proxy_trusted')):
            raise ValueError('managed_slot_uses_legacy_relay')
        if action in ('resume','retry') and db.read_now(lambda c:slots.impact_on(c,sid)['tasks']):raise ValueError('account_busy')
        if action=='settings':
            row.update(payload)
            def settings(c):
                snapshots.guard_on(c,job)
                c.execute('UPDATE public_slots SET name=?,tiers=?,exclusive=?,revision=revision+1,updated_at=? WHERE slot_id=?',
                    (row['name'],row['tiers'],row['exclusive'],clock.now(),sid))
                c.execute('UPDATE slot_snapshots SET name=?,tiers=?,revision=revision+1 WHERE slot_id=?',(row['name'],row['tiers'],sid))
            db.write_now(settings)
        elif action in ('pause','delete'):
            control(config,action,row)
            def stopped(c):
                snapshots.guard_on(c,job)
                if action=='delete' and any(slots.impact_on(c,sid).values()):raise ValueError('slot_not_empty')
                c.execute('UPDATE public_slots SET state=?,source=\'managed\',error=\'\',updated_at=? WHERE slot_id=?',('deleted' if action=='delete' else 'paused',clock.now(),sid))
                c.execute("UPDATE slot_snapshots SET status='stopped',schedulable=0,chrome_ready=0 WHERE slot_id=?",(sid,))
            db.write_now(stopped)
        else:
            # Only admin-supplied new routes undergo public address pinning; existing
            # operator-installed loopback relays stay in their trusted boundary.
            if action=='proxy':
                row['proxy_url']=pin_proxy(payload['proxy_url']);row['proxy_trusted']=0
            elif row['source']=='managed' and row['state']=='provisioning' and not row.get('proxy_trusted'):row['proxy_url']=pin_proxy(row['proxy_url'])
            observation=probe_egress(row['proxy_url'])
            if action=='probe' and row['state']=='paused':
                result=control(config,'inspect',row,observation)
            else:result=control(config,'ensure',row,observation)
            if not result.get('ready'):raise ValueError('runtime_not_ready')
            # Controller publishes the route atomically; worker mount stays read-only.
            route=chrome_transport.route(sid,config.get('chrome_config'))
            if route['timezone']!=observation['timezone']:raise ValueError('runtime_not_ready')
            def ready(c):
                snapshots.guard_on(c,job)
                paused=action=='probe' and row['state']=='paused'
                c.execute("UPDATE public_slots SET state=? WHERE slot_id=?",('paused' if paused else 'ready',sid))
                publish_snapshot(c,row,observation,not paused,clock.now())
                c.execute("UPDATE public_slots SET proxy_url=?,proxy_trusted=?,source='managed',state=?,error='',updated_at=? WHERE slot_id=?",(row['proxy_url'],row.get('proxy_trusted',0),'paused' if paused else 'ready',clock.now(),sid))
                # Changing proxy requires fresh account proof; never silently marks
                # prior captured identity ready on a new egress.
                if action!='proxy' and not paused:
                    for a in c.execute('SELECT * FROM public_slot_paused_accounts WHERE slot_id=?',(sid,)).fetchall():
                        c.execute('UPDATE accounts SET status=?,revision=revision+1 WHERE account_id=? AND slot_id=?',(a['prior_status'],a['account_id'],sid))
                    c.execute('DELETE FROM public_slot_paused_accounts WHERE slot_id=?',(sid,))
            db.write_now(ready)
        db.write_now(lambda c:c.execute("UPDATE public_slot_operations SET state='done',payload='{}',finished_at=? WHERE id=?",(clock.now(),ref)))
    except Exception as exc:
        known={'proxy_address_forbidden','proxy_format','controller_not_configured','controller_failed','runtime_not_ready','egress_probe_failed','account_busy','slot_not_empty','slot_changed','observation_superseded','managed_slot_uses_legacy_relay'}
        code=str(exc) if str(exc) in known else 'slot_operation_failed'
        def failed(c):
            if not snapshots.current_on(c,job,clock.now()):return
            c.execute("UPDATE public_slot_operations SET state='failed',error=?,payload='{}',finished_at=? WHERE id=?",(code,clock.now(),ref))
            if code != 'managed_slot_uses_legacy_relay':
                c.execute("UPDATE public_slots SET error=?,state=CASE WHEN state IN ('provisioning','maintenance') THEN 'failed' ELSE state END WHERE slot_id=?",(code,sid))
        db.write_now(failed)
        raise ValueError(code) from None


def sync_owned(db,config,*,selected=None,job=None,generation=None):
    rows=db.read_now(lambda c:[dict(r) for r in c.execute("SELECT * FROM public_slots WHERE source='managed' AND state<>'deleted'")])
    if selected is not None:
        rows=[row for row in rows if row['slot_id'] in selected]
        if {row['slot_id'] for row in rows} != selected:
            raise ValueError('managed_slot_missing')
        if any(row['proxy_trusted'] for row in rows):
            raise ValueError('managed_slot_uses_legacy_relay')
    for row in rows:
        sid=row['slot_id']
        db.read_now(lambda c:snapshots.guard_on(c,job,sid,generation))
        try:
            route=chrome_transport.route(sid,config.get('chrome_config'))
            ready=chrome_transport.runtime_ready(route)
            from .chrome_worker import probe_egress
            observation=probe_egress(row['proxy_url']) if ready and row['state']=='ready' else None
            def save(c):
                snapshots.guard_on(c,job,sid,generation)
                fresh=slots.get_on(c,sid)
                if fresh['revision'] != row['revision'] or fresh['proxy_url'] != row['proxy_url']:
                    return
                snap=c.execute('SELECT exit_ip,proxy_timezone,proxy_id FROM slot_snapshots WHERE slot_id=?',(sid,)).fetchone()
                if snap:
                    try:
                        chrome_transport.require_slot_route(route,snap)
                    except ValueError as exc:
                        c.execute('UPDATE slot_snapshots SET chrome_ready=0,schedulable=0,last_error=?,last_synced_at=? WHERE slot_id=?',(str(exc),clock.now(),sid))
                        return
                if observation and snap and (observation['exit_ip']!=snap['exit_ip'] or observation['timezone']!=snap['proxy_timezone']):
                    c.execute("UPDATE slot_snapshots SET last_error='egress_drift',schedulable=0,last_synced_at=? WHERE slot_id=?",(clock.now(),sid))
                    return
                c.execute("UPDATE slot_snapshots SET last_synced_at=?,chrome_ready=?,schedulable=?,last_error=CASE WHEN last_error IN ('runtime_unavailable','proxy_route_mismatch','timezone_route_mismatch') THEN '' ELSE last_error END WHERE slot_id=?",(clock.now(),int(ready),int(ready and fresh['state']=='ready'),sid))
            db.write_now(save)
        except (ValueError,OSError):
            def failed(c):
                snapshots.guard_on(c,job,sid,generation)
                fresh=slots.get_on(c,sid)
                if fresh['revision'] == row['revision'] and fresh['proxy_url'] == row['proxy_url']:
                    c.execute("UPDATE slot_snapshots SET chrome_ready=0,schedulable=0,last_error='runtime_unavailable' WHERE slot_id=?",(sid,))
            db.write_now(failed)
