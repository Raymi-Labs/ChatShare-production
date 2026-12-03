"""Loopback-only benefits scenarios, using the same A/B logins in isolated databases.

No upstream credentials, production database, payments, or system clock changes.
Each scenario owns a new disposable database; existing scenario data stays intact.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time

SOURCE = Path(os.environ.get('CHATSHARE_E2E_SOURCE', Path(__file__).resolve().parents[2])).resolve()
ACTORS = json.loads(Path(os.environ.get('CHATSHARE_E2E_ACCOUNTS', Path.home()/'.chatshare-ops/session-isolation/accounts.json')).read_text())
assert sorted(x['label'] for x in ACTORS) == ['A', 'B'] and len(ACTORS) == 2
sys.path[:0] = [str(SOURCE/'tests'), str(SOURCE)]
import conftest  # pins isolated runtime before importing application
from utils import configs, store, promotions, promotion_pool, ratelimit
from test_memory_fixture_support import prepared_memory_off
from fastapi import Request, HTTPException
from jinja2 import FileSystemLoader

PORT = int(os.environ.get('CHATSHARE_E2E_PORT', '8877'))
configs.enable_gateway = True
configs.require_email_verification = False
configs.chat_website_origin = f'http://127.0.0.1:{PORT}'
configs.chat_origins = {tier:f'https://{tier}.chatshare.test' for tier in ('plus','pro','free')}
configs.chat_hosts = {tier:f'{tier}.chatshare.test' for tier in ('plus','pro','free')}
for folder in ('templates','static'):
    if (SOURCE/folder).exists():
        Path(folder).symlink_to(SOURCE/folder, target_is_directory=True)
from app import app, templates
from gateway import user, admin
configs.signin_ip_rate_limit = 0
configs.signin_email_rate_limit = 0
admin.admin_password = 'synthetic-local-e2e-admin'
templates.env.loader = FileSystemLoader(str(SOURCE/'templates'))

PASSWORDS = {u['label']:user.hash_password(u['password']) for u in ACTORS}
SCENARIOS = {'new','pending','daily','third','seventh','paid','ended','empty','multiple','custom','expired','unavailable'}
current = {}


def setup(name):
    assert name in SCENARIOS
    store._DB_PATH = str(Path(tempfile.mkdtemp(prefix='chatshare-e2e-'+name+'-'))/'fixture.db')
    store._INITIALIZED = False
    store.init_db()
    now = int(time.time())
    for u in ACTORS:
        ratelimit.reset('benefits:'+u['email'])
        store.create_user_with_trial(u['email'],password_hash=PASSWORDS[u['label']],seed='fixed-'+u['label'],
                                    status='active',trial_tier='plus',trial_total=0,trial_seconds=3600)
    for tier in ('plus','pro'):
        token='synthetic-'+tier
        store.upsert_account(token,plan_type=tier,status='healthy')
        prepared_memory_off(token,now=now)
        promotion_pool.set_purpose(store.get_account(token)['account_id'],'benefits',now=now)
    if name == 'empty':
        current.update(name=name, code='',campaign_id=None)
        return current
    rule={'welcome_tier':'pro','welcome_hours':12,'checkin_enabled':False,'first_purchase_enabled':False} if name=='custom' else None
    campaign=promotions.create_campaign('固定验收活动',code='E2E-WELCOME',starts_at=now-45*86400,
        ends_at=now+30*86400,eligibility_group='e2e-welcome',rules=rule,now=now)
    promotions.set_campaign_status(campaign['id'],'active',now=now)
    current.update(name=name,code=campaign['code'],campaign_id=campaign['id'])
    if name in ('new','custom','unavailable'):
        if name=='unavailable':
            for tier in ('plus','pro'):store.upsert_account('synthetic-'+tier,plan_type=tier,status='unhealthy')
        return current
    start=now-({'third':2,'seventh':6,'ended':16,'expired':9}.get(name,0))*86400
    for u in ACTORS:
        state=promotions.redeem(u['email'],campaign['code'],now=start)
        if name in ('pending','expired'):continue
        for tier in ('plus','pro'):prepared_memory_off('synthetic-'+tier,now=start)
        promotions.activate(u['email'],state['rewards'][0]['id'],now=start)
        count={'third':2,'seventh':6,'ended':2}.get(name,0)
        for day in range(count):promotions.checkin(u['email'],now=start+day*86400,campaign_id=campaign['id'])
        if name=='paid':
            store.create_order('fixture-paid-'+u['label'],u['email'],'plus-shared-1m','0',payment_provider='admin')
            store.settle_order('fixture-paid-'+u['label'],now=now)
    if name=='multiple':
        later=promotions.create_campaign('后续推广活动',code='E2E-LATER',starts_at=now-1,ends_at=now+86400,
            eligibility_group='e2e-later',rules={'welcome_tier':'pro','welcome_hours':12,'checkin_enabled':False,'first_purchase_enabled':False})
        promotions.set_campaign_status(later['id'],'active')
        current['later_id']=later['id']
    for tier in ('plus','pro'):prepared_memory_off('synthetic-'+tier,now=now)
    return current


@app.post('/__e2e/scenario/{name}')
async def scenario(name:str,request:Request):
    if request.client.host not in ('127.0.0.1','::1') or name not in SCENARIOS:raise HTTPException(403)
    return setup(name)


@app.get('/__e2e/state/{label}')
async def state(label:str,request:Request):
    if request.client.host not in ('127.0.0.1','::1'):raise HTTPException(403)
    actor=next((u for u in ACTORS if u['label']==label),None)
    if not actor:raise HTTPException(404)
    s=promotions.state(actor['email'])
    return {'participating':s['participating'],'signins':len(s['signins']),
            'rewards':[{'id':r['id'],'tier':r['tier'],'status':r['status'],'seconds':r['seconds'],'expires_at':r.get('expires_at')} for r in s['rewards']]}


fixtures=[r for r in app.router.routes if getattr(r,'path','').startswith('/__e2e/')]
app.router.routes[:]=fixtures+[r for r in app.router.routes if r not in fixtures]
setup('new')
if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=PORT,lifespan='off',access_log=False)
