"""TC-001 UI boundary through the real mirror renderer and local Chromium.

Live observation: the official new-chat page uses role=radio controls named
Chat and Work. Work was able to switch to "What should we work on?" without an
unavailable notice. HTTP Work rejection alone does not meet the UI promise.

The synthetic upstream shell below only models that observed interaction.
Production injection must intercept it in root and conversation pages; the
fixture must never implement the guard. This does not replace live upstream QA.
"""
from pathlib import Path
import shutil
import subprocess

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
import pytest

from gateway import chatgpt
from utils import globals as runtime

BROWSER = Path(__file__).with_name('work_ui_browser.cjs')
FRONTEND = '''<!doctype html><html><head><meta charset="utf-8">
<title>ChatGPT observed mode fixture</title>
<script type="application/json" id="client-bootstrap">
{"authStatus":"logged_in","session":{},"user":{}}</script>
</head><body>
<div id="mode-picker" role="radiogroup" aria-label="Chat mode">
<button role="radio" aria-checked="true">Chat</button>
<button role="radio" aria-checked="false">Work</button>
</div>
<h1>What can I help with?</h1>
<textarea aria-label="Message"></textarea>
<p>Discuss work, homework or a working example in ordinary Chat.</p>
<button id="examples">Show work examples</button>
<script>
window.upstream={workSwitches:0,chatClicks:0,exampleClicks:0};
function selectMode(name) {
  if(name==='Work') {
    upstream.workSwitches++;
    document.querySelector('h1').textContent='What should we work on?';
  } else {
    upstream.chatClicks++;
    document.querySelector('h1').textContent='What can I help with?';
  }
  for(const radio of document.querySelectorAll('#mode-picker [role=radio]'))
    radio.setAttribute('aria-checked', String(radio.textContent===name));
}
document.addEventListener('click', event=>{
  const radio=event.target.closest('#mode-picker [role=radio]');
  if(radio) selectMode(radio.textContent);
  if(event.target.closest('#examples')) upstream.exampleClicks++;
});
document.addEventListener('keydown', event=>{
  const radio=event.target.closest('#mode-picker [role=radio]');
  if(!radio) return;
  if(['Enter',' '].includes(event.key)) { event.preventDefault();selectMode(radio.textContent); }
  if(event.key==='ArrowRight' && radio.textContent==='Chat') {
    event.preventDefault();selectMode('Work');
  }
});
</script></body></html>'''


@pytest.fixture
def mirror_client(monkeypatch):
    async def resolve(_token):
        return 'synthetic-account'

    async def verify(_token):
        return 'synthetic-access-token'

    async def frontend(_request_token, _access, _fingerprint):
        return FRONTEND

    monkeypatch.setattr(chatgpt, '_entitled', lambda _seed: True)
    monkeypatch.setattr(chatgpt, 'get_real_req_token', resolve)
    monkeypatch.setattr(chatgpt, 'verify_token', verify)
    monkeypatch.setattr(chatgpt, 'get_fp', lambda _token: {})
    monkeypatch.setattr(chatgpt, 'build_session', lambda _token: {
        'user': {'id': 'synthetic-user'}, 'account': {'id': 'synthetic-account', 'planType': 'plus'},
    })
    monkeypatch.setattr(chatgpt, 'get_frontend_template', frontend)
    monkeypatch.setattr(chatgpt, 'get_cached_frontend', lambda _token, _access: None)
    monkeypatch.setattr(chatgpt, 'resolve_seed_token', lambda _request: 'synthetic-seed')
    monkeypatch.setattr(runtime, 'seed_map', {'synthetic-seed': {'conversations': ['owned-conversation']}})
    app = FastAPI()
    app.add_api_route('/', chatgpt.chatgpt_html, methods=['GET'], response_class=HTMLResponse)
    app.add_api_route('/c/{conversation_id}', chatgpt.conversation_page, methods=['GET'], response_class=HTMLResponse)
    return TestClient(app)


@pytest.mark.parametrize('path,action', [
    ('/?token=synthetic-seed', 'click'),
    ('/?token=synthetic-seed', 'enter'),
    ('/?token=synthetic-seed', 'space'),
    ('/?token=synthetic-seed', 'arrow'),
    ('/?token=synthetic-seed', 'dynamic'),
    ('/c/owned-conversation', 'click'),
    ('/?token=synthetic-seed', 'chat'),
])
def test_work_ui_policy_on_production_rendered_page(mirror_client, tmp_path, path, action):
    response = mirror_client.get(path)
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/html')
    assert 'localStorage.clear()' in response.text
    document = tmp_path / 'rendered-mirror.html'
    document.write_text(response.text, encoding='utf-8')
    node = shutil.which('node')
    assert node, 'TC-001 browser evidence requires Node.js; missing runtime is not a pass'
    result = subprocess.run([node, str(BROWSER), str(document), action],
                            capture_output=True, text=True, timeout=35)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"result":"passed"' in result.stdout
