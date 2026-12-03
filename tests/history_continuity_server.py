"""Isolated browser fixture: real boundary/owner routing, synthetic upstream."""
import json
import sys
from pathlib import Path
import uuid

ROOT = Path(__import__('os').environ.get('CHATSHARE_E2E_SOURCE', Path(__file__).resolve().parents[1])).resolve()
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
import conftest  # isolates DB/env before application imports
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from gateway import chat_access
from gateway.history_continuity import browser_config
from utils import configs, store, globals

store.init_db()
configs.chat_hosts = {'plus': '127.0.0.1:8856'}
configs.chat_origins = {'plus': 'http://127.0.0.1:8856'}
configs.chat_website_origin = 'http://website.test'
actors = {}
for token in ('welfare', 'formal'):
    store.upsert_account(token, plan_type='plus', status='healthy')
old, new = [store.get_account(t)['account_id'] for t in ('welfare', 'formal')]
with store._connect() as conn:
    conn.execute('INSERT INTO promotion_pool VALUES(?,?,?)', (old, 'benefits', 1))
for label in ('A', 'B'):
    email = label.lower() + '@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed='seed-'+label,
                                status='active', trial_tier='plus', trial_total=3)
    uid = store.get_user_auth(email)['user_id']
    promo = chat_access.ChatAccess(uid, 'promotion-plus', 'plus', old, 1)
    paid = chat_access.ChatAccess(uid, 'paid-'+label, 'plus', new, 1)
    cid = str(uuid.uuid4())
    marker = chat_access._current.set(promo)
    chat_access.save_conversation(promo.owner, cid, label+' trial notes', '2026-09-25')
    chat_access._current.reset(marker)
    actors[label] = (promo, paid, cid)
chat_access.chat_sessions.authorize_session = lambda secret, host: vars(actors[secret[0]][1 if secret.endswith('paid') else 0]) if secret and secret[0] in actors else None
web = FastAPI()


@web.api_route('/backend-api/{rest:path}', methods=['GET', 'POST'])
async def backend(request: Request, rest: str):
    context = chat_access.current()
    if rest == 'conversations':
        return {'items': chat_access.history()}
    if rest.startswith('conversation/'):
        cid = rest.split('/')[1]
        if cid not in [r['id'] for r in chat_access.history()]:
            return JSONResponse({'detail':'not found'}, status_code=404)
    if request.method == 'POST' and rest == 'conversation':
        body = await request.json()
        cid = body.get('conversation_id') or str(uuid.uuid4())
        chat_access.save_conversation(context.owner, cid, 'New formal notes', '2026-09-26')
    return {'account': 'welfare' if context.account_id == old else 'formal',
            'owner': context.owner, 'continuation': context.is_continuation}


@web.get('/{path:path}')
async def page(request: Request, path: str):
    cid = path[2:] if path.startswith('c/') else ''
    label = 'A' if chat_access.current().user_id == actors['A'][0].user_id else 'B'
    rows = chat_access.history()
    links = ''.join('<p><a href="/c/'+r['id']+'">'+r['title']+'</a></p>' for r in rows)
    script = '''<script>
    document.querySelector('form').onsubmit=async e=>{e.preventDefault();
      const r=await fetch('/backend-api/conversation',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({conversation_id:CID||null})});
      document.querySelector('#result').textContent=JSON.stringify(await r.json());};
    document.querySelector('#upload').onclick=async()=>{const r=await fetch('/backend-api/files/file-example/download');document.querySelector('#result').textContent=JSON.stringify(await r.json());};
    </script>'''.replace('CID', json.dumps(cid))
    html = '<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><style>body{font:16px system-ui;margin:24px auto;max-width:700px;padding:12px}form{display:flex;flex-direction:column}#result{overflow-wrap:anywhere}</style></head><body><h1>历史连续性验收 '+label+'</h1><a href="/">新对话</a>'+links+'<form><textarea id="prompt-textarea"></textarea><button>发送</button></form><button id="upload">文件</button><p id="result"></p>'+script+'</body></html>'
    policy = (ROOT / 'gateway/history_continuity.js').read_text().replace(
        '__CHATSHARE_CONTINUITY__', json.dumps(browser_config(chat_access.current())))
    return HTMLResponse(html.replace('<head>', '<head><script>'+policy+'</script>'))


boundary = chat_access.ChatAccessBoundary(web)
async def app(scope, receive, send):
    # HTTP-only local fixture; production tests use the real Secure host cookie.
    scope = {**scope, 'headers': [(k, v.replace(b'fixture-session=', b'__Host-chatshare-session='))
                                  if k == b'cookie' else (k, v) for k, v in scope.get('headers', [])]}
    await boundary(scope, receive, send)
if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=8856, access_log=False)
