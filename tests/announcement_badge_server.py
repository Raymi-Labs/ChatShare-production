"""Loopback-only announcement fixture; isolated database, synthetic users."""
from pathlib import Path
import sys
ROOT = Path(__import__('os').environ.get('CHATSHARE_E2E_SOURCE', Path(__file__).resolve().parents[1])).resolve()
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
import conftest
from utils import configs, store
configs.enable_gateway = True
configs.turnstile_site_key = ''
configs.turnstile_secret_key = ''
for name in ('templates', 'static'):
    Path(name).symlink_to(ROOT / name, target_is_directory=True)
store.init_db()
from app import app as application, templates
from gateway import user
from utils import communications
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from jinja2 import FileSystemLoader
app = FastAPI()
templates.env.loader = FileSystemLoader(str(ROOT / 'templates'))
for actor in ('a', 'b'):
    store.create_user_with_trial(actor+'@example.test', password_hash='synthetic', seed=actor, status='active', trial_tier='plus', trial_total=3)

@app.get('/fixture/login/{actor}')
async def login(request: Request, actor: str):
    assert actor in ('a', 'b')
    response = RedirectResponse('/dashboard', status_code=303)
    user._set_session_cookies(request, response, actor+'@example.test')
    return response

@app.post('/fixture/publish/{title}')
async def publish(title: str):
    eid = communications.save(title, '这是一条公告。\n验证时间流和独立已读状态。', True)
    communications.set_published(eid, True)
    return {'id': eid}

app.router.routes.extend(application.routes)
if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=8897, log_level='warning')
