"""Isolated referral browser fixture; never loads operational users or credentials."""
from pathlib import Path
import sys
import json
import time

ROOT = Path(__import__('os').environ.get('CHATSHARE_E2E_SOURCE', Path(__file__).resolve().parents[1])).resolve()
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
import conftest  # noqa: E402: isolates all runtime paths before app import
from utils import configs, store
configs.enable_gateway = True
configs.require_email_verification = False
configs.turnstile_site_key = ''
configs.turnstile_secret_key = ''
configs.site_base_url = 'http://127.0.0.1:8896'
for name in ('templates', 'static'):
    Path(name).symlink_to(ROOT / name, target_is_directory=True)
store.init_db()
from app import app as application, templates
from gateway import user, admin, generation, chat_access
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, HTMLResponse, StreamingResponse
from jinja2 import FileSystemLoader
from utils import referrals, promotions, usage_details
from test_memory_fixture_support import benefits_account, prepared_memory_off

app = FastAPI()
templates.env.loader = FileSystemLoader(str(ROOT / 'templates'))
admin.admin_password = 'synthetic-referral-admin'
admin.admin_ip_whitelist = []
now = int(time.time())
for actor in ('a', 'b'):
    store.create_user_with_trial(f'{actor}@example.test', password_hash=user.hash_password('synthetic-password'), seed='ref-browser-'+actor, status='active', trial_tier='plus', trial_total=0, trial_seconds=3600)
store.upsert_account('ref-browser-plus', status='healthy', plan_type='plus')
prepared_memory_off('ref-browser-plus', now=now)
benefits_account('ref-browser-plus', now=now)
campaign = promotions.create_campaign('群友七天体验', code='BROWSER-GROUP', starts_at=now-60, ends_at=now+86400)
promotions.set_campaign_status(campaign['id'], 'active')
ref = referrals.code_for('a@example.test')
small = promotions.create_campaign('小额活动',code='BROWSER-SMALL',starts_at=now-60,ends_at=now+86400,rules={'welcome_hours':12})
promotions.set_campaign_status(small['id'],'active')


@app.get('/fixture/start')
async def start():
    return RedirectResponse('/register?ref=' + ref + '&code=BROWSER-GROUP', status_code=303)


@app.get('/fixture/login/{actor}')
async def login(request: Request, actor: str):
    assert actor in ('a', 'b')
    response = RedirectResponse('/dashboard', status_code=303)
    user._set_session_cookies(request, response, actor + '@example.test')
    return response


@app.get('/fixture/admin')
async def admin_login():
    response = RedirectResponse('/admin/promotions', status_code=303)
    response.set_cookie('admin_auth', 'synthetic-referral-admin')
    return response


@app.get('/fixture/small')
async def small_login(request: Request):
    email='small@example.test'
    if not store.get_user_auth(email):
        store.create_user_with_trial(email,password_hash='synthetic',seed='small-browser',status='active',trial_tier='plus',trial_total=0,trial_seconds=3600,referral_code=ref)
    response=RedirectResponse('/benefits?code=BROWSER-SMALL',status_code=303)
    user._set_session_cookies(request,response,email)
    return response


@app.get('/fixture/small-state')
async def small_state():
    return promotions.state('small@example.test',code='BROWSER-SMALL')


@app.get('/fixture/state')
async def state():
    return {'referral': referrals.state('a@example.test'), 'newcomer': promotions.state('browser-new@example.test')}



@app.get('/chat/enter/{eid}')
async def synthetic_chat(request: Request, eid: str):
    email = user._current_email(request)
    assert any(e['entitlement_id'] == eid for e in promotions.state(email)['entries'])
    return HTMLResponse("""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><h1>隔离测试聊天</h1><p>此页使用合成上游回复验证发奖，不连接官网。</p><button id="failed">测试失败回复</button><button id="complete">发送完整回复</button><pre id="result"></pre><script>for(const mode of ['failed','complete'])document.getElementById(mode).onclick=async()=>{document.getElementById('result').textContent=await(await fetch('/fixture/send?mode='+mode,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model:'chat'})})).text()};</script></html>""")


@app.post('/fixture/send')
@generation.generation_lifetime
async def synthetic_send(request: Request):
    email = user._current_email(request)
    entry = promotions.state(email)['entries'][0]
    account = store.get_account('ref-browser-plus')
    owner = store.get_user_auth(email)
    with store._connect() as conn:
        mount = promotions.live(conn, owner['user_id'], entry['entitlement_id'], int(time.time()))
    access = chat_access.ChatAccess(owner['user_id'], entry['entitlement_id'], 'plus', account['account_id'], mount.generation)
    token = chat_access._current.set(access)
    try:
        await generation.admit_generation(request, 'ref-browser-plus')
        async def events():
            if request.query_params.get('mode') == 'failed':
                yield b'data: {"type":"error","error":{"code":"synthetic"}}\n\n'
            else:
                message = {'author': {'role':'assistant'}, 'status':'finished_successfully', 'end_turn':True, 'content':{'content_type':'text','parts':['完整回复已送达']}}
                yield ('data: ' + json.dumps({'message': message}) + '\n\n').encode()
            yield b'data: [DONE]\n\n'
        return StreamingResponse(generation.observe_generation_stream(request, events()), media_type='text/event-stream')
    finally:
        chat_access._current.reset(token)


app.router.routes.extend(application.routes)

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=8896, log_level='warning')
