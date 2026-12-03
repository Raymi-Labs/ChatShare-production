"""Loopback-only synthetic pool UI fixture; no real credentials or upstream calls."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__import__('os').environ.get('CHATSHARE_E2E_SOURCE', Path(__file__).resolve().parents[1])).resolve()
WORK = Path(os.environ.get('POOL_TEST_WORK', ROOT / 'work/pool-experience'))
WORK.mkdir(parents=True, exist_ok=True)
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
import conftest  # isolates cwd/env before importing application code
for name in ('static', 'templates'):
    Path(name).symlink_to(ROOT / name, target_is_directory=True)
os.environ.update(APP_ENV='test', PAYMENT_PROVIDER='mock', ADMIN_IP_WHITELIST='127.0.0.1',
                  USER_SESSION_SECRET='synthetic-pool-workspace-secret', INIT_APPLY_ON_EMPTY='false', ENABLE_GATEWAY='true')
from utils import configs, store
configs.enable_gateway = True
configs.max_shared_seeds_per_account = 3
configs.app_env = 'test'
store._DB_PATH = str(Path(tempfile.mkdtemp(prefix='fixture-', dir=WORK)) / 'fleet.sqlite')
store._INITIALIZED = False
store.init_db()
from app import app, templates
from jinja2 import FileSystemLoader
templates.env.loader = FileSystemLoader(str(ROOT / 'templates'))
from gateway import admin, admin_pool
admin.admin_password = 'test-admin-password'
from test_pool_inventory import account, purchase
from utils import pool_inventory, promotion_pool
accounts = []
for i in range(int(os.environ.get('POOL_TEST_ACCOUNTS', '20'))):
    tier = ('plus', 'pro', 'plus', 'free', 'prolite')[i % 5]
    token = account(f'fleet-{i:03d}', tier)
    accounts.append(token)
    if i % 5 == 2:
        promotion_pool.set_purpose(store.get_account(token)['account_id'], 'benefits')
for i, token in enumerate(accounts):
    row = store.get_account_snapshot(token=token)
    if i == 5:
        store.set_account_status(token, 'unhealthy')
        pool_inventory.record_diagnostic(row, {'result':'failed','reason':'invalid_credential'}, int(time.time()))
    if i == 10:
        pool_inventory.control(row['account_id'], 'pause')
    if i == 15:
        pool_inventory.control(row['account_id'], 'archive')
purchase('test-a@pool.example.test')
purchase('test-b@pool.example.test', 'pro')

# Exercise real import/qualification through a synthetic upstream transport only.
from test_import_qualification import support
from chatgpt import refreshToken
from utils import fleet_health
upstream = support.Upstream()
def fixture_at(**kwargs):
    kwargs['exp'] = int(time.time()) + 7200
    return conftest.build_access_token(**kwargs)
payloads = [support.session(upstream, fixture_at, suffix=key) for key in ('ui-good', 'ui-rejected')]
upstream.records[1]['_me_user'] = 'different-user'
fleet_health.Client = refreshToken.Client = support.client_type(upstream)
configs.chatgpt_base_url_list = ['https://chatgpt.test']
configs.proxy_url_list = []
(WORK / 'import-fixtures.json').write_text(json.dumps(payloads))

if __name__ == '__main__':
    import asyncio
    import threading
    import uvicorn
    from utils import import_qualification
    def qualification_worker():
        async def run():
            while True:
                await import_qualification.run_pending_imports()
                await asyncio.sleep(.2)
        asyncio.run(run())
    threading.Thread(target=qualification_worker, daemon=True).start()
    uvicorn.run(app, host='127.0.0.1', port=int(os.environ.get('POOL_TEST_PORT', '8799')), lifespan='off', access_log=False)
