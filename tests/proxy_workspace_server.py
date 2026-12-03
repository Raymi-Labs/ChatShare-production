"""Isolated proxy workbench fixture; synthetic probes, no production credentials."""
import asyncio
import os
from pathlib import Path
import sys
import time

ROOT = Path(__import__('os').environ.get('CHATSHARE_E2E_SOURCE', Path(__file__).resolve().parents[1])).resolve()
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
import conftest
for name in ('templates', 'static'):
    Path(name).symlink_to(ROOT / name, target_is_directory=True)
os.environ.update(APP_ENV='test', ADMIN_IP_WHITELIST='127.0.0.1', INIT_APPLY_ON_EMPTY='false')
from utils import store, globals as state, node_probe, proxy_probe
store.init_db()
from app import app, templates
from jinja2 import FileSystemLoader
templates.env.loader = FileSystemLoader(str(ROOT / 'templates'))
from gateway import admin, admin_nodes, website_assets
app.router.routes.sort(key=lambda r: 0 if getattr(r, 'path', '').startswith('/website-assets/') else 1)
admin.admin_password = 'test-admin-password'
from test_pool_inventory import account
state.routing_config = {'proxies':[], 'bindings':{}, 'groups':[]}
for i in range(int(os.environ.get('PROXY_TEST_NODES', '20'))):
    url = f'socks5h://fixture:synthetic-pass@127.0.0.{i%250+1}:{12000+i}'
    state.routing_config['proxies'].append({'name':f'出口 {i+1:03d}', 'proxy_url':url})
    if i < 6:
        token=account(f'proxy-fixture-{i}', ('plus','pro','free')[i%3])
        state.routing_config['bindings'][token]={'proxy_url':url, 'proxy_name':f'出口 {i+1:03d}'}
    if i % 4 != 3:
        node_probe._record(url,ok=i%4!=1,tier=2,latency_ms=180+i*25,
                           detail={} if i%4!=1 else {'error':'connect timeout'})
        if i%4==1:
            proxy_probe._nodes[url] = proxy_probe._NodeState(proxy_url=url, state='unusable')
async def probe(url):
    await asyncio.sleep(.1)
    ok='bad-host' not in url
    node_probe._record(url,ok=ok,tier=2,latency_ms=125,detail={} if ok else {'error':'connect timeout'})
    return ok,125
node_probe.probe_node=probe
if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=int(os.environ.get('PROXY_TEST_PORT','8846')),lifespan='off',access_log=False)
