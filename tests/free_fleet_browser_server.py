"""Loopback browser proof: real entry/auth/storage/accounting; synthetic chat UI.

No production files or upstream credentials are loaded. This proves the new
fleet integration, not compatibility with a live official Free web session.
"""
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / 'work/free-fleet'
WORK.mkdir(parents=True, exist_ok=True)
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
import conftest  # isolates runtime before application imports
for name in ('static', 'templates'):
    Path(name).symlink_to(ROOT / name, target_is_directory=True)
from utils import configs, store
configs.enable_gateway = True
configs.chat_website_origin = 'https://chatshare.test:8799'
configs.chat_origins = {tier: f'https://{tier}.chatshare.test:8799' for tier in ('plus', 'pro', 'free')}
configs.chat_hosts = {tier: value.removeprefix('https://') for tier, value in configs.chat_origins.items()}
store.init_db()
from app import app, templates
from gateway import admin, chat_access, chat_entry, generation, saas, user
from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from jinja2 import FileSystemLoader
from test_memory_fixture_support import prepared_memory_off
templates.env.loader = FileSystemLoader(str(ROOT / 'templates'))
admin.admin_password = 'test-admin-password'
NOW = int(time.time())
for n in range(2):
    store.create_user_with_trial(f'free{n}@example.test', password_hash='synthetic', seed=f'free-seed-{n}',
                                 status='active', trial_tier='plus', trial_total=3)
store.upsert_account('synthetic-free', status='healthy', plan_type='free')
prepared_memory_off('synthetic-free', now=NOW)


@app.get('/fixture/login/{number}')
async def login(request: Request, number: int):
    response = RedirectResponse('/dashboard', status_code=303)
    user._set_session_cookies(request, response, f'free{number}@example.test')
    return response


@app.get('/fixture/stats')
async def stats():
    with store._connect() as conn:
        return {'seats': conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0],
                'trial_used': conn.execute('SELECT SUM(used) FROM trial_grants').fetchone()[0],
                'success': conn.execute("SELECT COUNT(*) FROM usage_details WHERE outcome='success'").fetchone()[0]}


@app.get('/fixture/history')
async def history():
    return chat_access.history()


@app.post('/fixture/send')
@generation.generation_lifetime
async def send(request: Request):
    context = chat_access.current()
    if context is None:
        raise HTTPException(401)
    await generation.admit_generation(request, chat_access.credential(), context.owner)
    body = await request.json()
    cid = body.get('conversation_id') or 'conversation-' + context.user_id
    if not chat_access.save_conversation(context.owner, cid, '公益聊天', str(time.time())):
        raise HTTPException(404)
    async def events():
        message = {'conversation_id': cid, 'message': {'author': {'role': 'assistant'},
            'status': 'finished_successfully', 'end_turn': True,
            'content': {'content_type': 'text', 'parts': ['公益测试回复']}}}
        yield ('data: ' + json.dumps(message) + '\n\n').encode()
        yield b'data: [DONE]\n\n'
    return StreamingResponse(generation.observe_generation_stream(request, events()), media_type='text/event-stream')


@app.get('/fixture/chat')
async def chat():
    if chat_access.current() is None:
        raise HTTPException(401)
    return HTMLResponse('''<!doctype html><meta charset="utf-8"><title>Free 公益聊天测试</title>
<h1>Free 公益聊天测试</h1><p>合成上游，仅验证本地入口与会话链路</p>
<textarea aria-label="消息"></textarea><button id="send">发送</button><pre id="reply"></pre>
<a href="/api/auth/signout">返回 Dashboard</a><script>
document.querySelector('#send').onclick=async()=>{
 const r=await fetch('/fixture/send',{method:'POST',headers:{'content-type':'application/json'},
 body:JSON.stringify({model:'chat',message:document.querySelector('textarea').value})});
 document.querySelector('#reply').textContent=r.status+' '+await r.text();};</script>''')


# Synthetic upstream page replaces only the final page; actual four-hop entry,
# website device authentication and ChatAccessBoundary remain installed.
async def root(request: Request):
    return await chat()
fixture_routes = [r for r in app.router.routes if getattr(r, 'path', '').startswith('/fixture/')]
app.router.routes[:] = fixture_routes + [r for r in app.router.routes if r not in fixture_routes]
for route in app.router.routes:
    if getattr(route, 'path', '') == '/' and 'GET' in getattr(route, 'methods', set()):
        from fastapi.routing import APIRoute
        replacement = APIRoute('/', root, methods=['GET'])
        app.router.routes[app.router.routes.index(route)] = replacement
        break

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=8799,
                lifespan='off', ssl_keyfile=str(WORK / 'key.pem'), ssl_certfile=str(WORK / 'cert.pem'), access_log=False)
