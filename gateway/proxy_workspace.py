"""Read model for the proxy workbench. Credentials never enter the payload."""
from collections import Counter
from contextlib import closing
import json
import hashlib
import time

from fastapi import Request
from fastapi.responses import JSONResponse
from utils import store, pool_inventory, proxy_observations, routing, node_migrations
from utils.antiban.concurrency import anon_id


def payload():
    from gateway import admin_nodes as nodes
    config = routing.get_routing_config() or {}
    by_token = {}
    all_accounts = []
    with closing(store._connect()) as conn, store.account_identity_snapshot(conn):
        for group in pool_inventory.groups(conn):
            representative = group[0]
            account = {'id': pool_inventory.group_id(group),
                       'email': representative.get('real_email') or '身份未识别',
                       'tier': representative.get('plan_type') or 'other',
                       'health': representative.get('status') or 'unknown',
                       'anons': [anon_id(r['token']) for r in group],
                       'href': nodes._pool_href(anon_id(representative['token']))}
            all_accounts.append(account)
            for r in group:
                by_token[r['token']] = account
        samples = {}
        # One bounded window query for the whole fleet, not one scan per card.
        for digest, sample in conn.execute('''SELECT digest,sample FROM (
            SELECT digest,sample,ROW_NUMBER() OVER(PARTITION BY digest ORDER BY at DESC) AS n
            FROM proxy_observations WHERE at >= ?) WHERE n <= 20''', (time.time()-86400,)):
            samples.setdefault(digest, []).append(json.loads(sample))
        task_ids = [r[0].removeprefix('proxy.task.') for r in conn.execute(
            "SELECT key FROM meta WHERE key LIKE 'proxy.task.%' ORDER BY json_extract(value,'$.created_at') DESC LIMIT 30")]
        deleted = []
        for k, v in conn.execute("SELECT key,value FROM meta WHERE key LIKE 'proxy.deleted.%'"):
            item = json.loads(v)
            deleted.append({'id': k.removeprefix('proxy.deleted.'), 'alias': nodes.mask_credentials(item['entry'].get('name','')), 'at':item['at']})
    rows = []
    for row in nodes._all_rows_sync():
        url = nodes._url_by_id(row['id'])
        accounts = {}
        for token, binding in config.get('bindings', {}).items():
            if binding.get('proxy_url') != url:
                continue
            account = by_token.get(token) or {'id': anon_id(token), 'email': '身份未识别',
                'tier': 'other', 'health': 'unknown', 'anons': [anon_id(token)], 'href': nodes._pool_href(anon_id(token))}
            accounts[account['id']] = account
        history = samples.get(proxy_observations.key(url), [])
        latest = history[0] if history else nodes._measurement(url)
        # Never present default runtime healthy as a measured success.
        health = ('untested' if not latest else ('degraded' if row['state']=='degraded' else 'healthy') if latest.get('ok')
                  else 'degraded' if row['state'] == 'degraded' else 'unusable')
        error = (history[0].get('error') if history else '最近检测失败') if latest and not latest.get('ok') else ''
        row.update(accounts=list(accounts.values()), unique_accounts=len(accounts),
                   egress='出口-' + hashlib.sha256(url.encode()).hexdigest()[:10],
                   tiers=dict(Counter(a['tier'] for a in accounts.values())), history=history,
                   health=health, error=error, latest=latest and {k: latest.get(k) for k in ('ts','ok','tier','latency_ms','status','country','exit_ip')},
                   admission='paused' if row['disabled'] else 'yes' if row['assignable'] else 'withheld')
        rows.append(nodes._public_row(row))
    events = node_migrations.list_migrations(100)
    return {'rows': rows, 'accounts': all_accounts, 'tasks': [nodes._public_task(nodes._task_or_404(t)) for t in task_ids],
            'events': [{**e, 'reason': nodes.mask_credentials(e.get('reason',''))} for e in events],
            'deleted': deleted, 'generated_at': time.time()}


async def data(request: Request):
    from gateway import admin_nodes as nodes
    nodes.admin_gate.require_admin_auth(request)
    return JSONResponse(payload(), headers={'Cache-Control': 'no-store'})


async def history(request: Request, node_id: str):
    from gateway import admin_nodes as nodes
    nodes.admin_gate.require_admin_auth(request)
    return JSONResponse({'rows':proxy_observations.history(nodes._url_by_id(node_id), 1000)}, headers={'Cache-Control':'no-store'})
