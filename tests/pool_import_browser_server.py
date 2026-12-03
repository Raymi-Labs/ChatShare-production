"""Local-only browser fixture: real routes/SQLite; synthetic upstream transport."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys

ROOT = Path(__import__('os').environ.get('CHATSHARE_E2E_SOURCE', Path(__file__).resolve().parents[1])).resolve()
WORK = Path(os.environ.get('POOL_TEST_WORK', ROOT / 'work/pool-import-repair')).resolve()
WORK.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT))
import conftest
for name in ('static', 'templates'):
    destination = Path.cwd() / name
    if not destination.exists():
        destination.symlink_to(ROOT / name, target_is_directory=True)
os.environ.update(APP_ENV='test', PAYMENT_PROVIDER='mock', ADMIN_IP_WHITELIST='127.0.0.1',
                  USER_SESSION_SECRET='synthetic-pool-browser-secret', INIT_APPLY_ON_EMPTY='false', ENABLE_GATEWAY='true')
from utils import store, configs
configs.enable_gateway = True
from utils import import_qualification as queue, fleet_health
store._DB_PATH = str(WORK / 'fixture.sqlite')
store._INITIALIZED = False
store.init_db()
from app import app, templates
from jinja2 import FileSystemLoader
templates.env.loader = FileSystemLoader(str(ROOT / 'templates'))
from gateway import admin, admin_pool
admin.admin_password = 'test-admin-password'
configs.max_shared_seeds_per_account = 3
configs.chatgpt_base_url_list = ['https://synthetic-upstream.test']
spec = importlib.util.spec_from_file_location('qualification_browser', ROOT / 'tests/acceptance/chatshare/test_tc_003_qualification.py')
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)
upstream = support.Upstream()
payloads = [support.session(upstream, conftest.build_access_token, suffix=str(i)) for i in range(10)]
for i, (payload, record) in enumerate(zip(payloads, upstream.records)):
    payload['user']['email'] = record['user']['email'] = f'import{i}@upstream.test'
    if i >= 8:
        record['_failure'] = 'network'
    if i == 7:
        payload.pop('sessionToken')
original = upstream.send
active = peak = 0
async def send(*args, **kwargs):
    global active, peak
    active += 1
    peak = max(peak, active)
    try:
        await asyncio.sleep(.2)
        return await original(*args, **kwargs)
    finally:
        active -= 1
upstream.send = send
fleet_health.Client = support.client_type(upstream)
from chatgpt import refreshToken
refreshToken.Client = support.client_type(upstream)
(WORK / 'payload.json').write_text(json.dumps(payloads))

@app.post('/fixture/recover')
async def recover():
    for record in upstream.records:
        record.pop('_failure', None)
    return {'ok': True}

@app.get('/fixture/stats')
async def stats():
    return {'peak': peak, 'calls': len(upstream.calls)}

@app.post('/fixture/rotate')
async def rotate():
    record = upstream.records[0]
    old = record['sessionToken']
    new = old + '-rotated'
    store.rename_account(old, new)
    record['sessionToken'] = new
    return {'ok': True}

@app.post('/fixture/occupy')
async def occupy():
    token = upstream.records[0]['sessionToken']
    store.upsert_user('synthetic-occupied-seat', current_account=token, plan_type='plus', status='active')
    return {'ok': True}

# The real application ends with a gateway catch-all. Keep fixture controls
# ahead of it; these routes exist only in this loopback-only test process.
fixture_routes = [r for r in app.router.routes if getattr(r, 'path', '').startswith('/fixture/')]
app.router.routes[:] = fixture_routes + [r for r in app.router.routes if r not in fixture_routes]

async def run():
    import uvicorn
    async def worker():
        while True:
            await queue.run_pending_imports()
            await asyncio.sleep(.3)
    task = asyncio.create_task(worker())
    try:
        await uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=8798, lifespan='off', access_log=False)).serve()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

asyncio.run(run())
