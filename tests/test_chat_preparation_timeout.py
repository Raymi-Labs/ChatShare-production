"""PI-01..04: real HTTP stalls, real background/headful browser, no production traffic."""
from pathlib import Path
import os
import shutil
import subprocess

from gateway.chat_ui_policy import inject_chat_ui_policy


FRONTEND = '''<!doctype html><html><head><meta charset="utf-8"></head><body>
<form id="composer"><textarea id="prompt-textarea">保留这份草稿</textarea>
<button id="composer-submit-button" data-testid="send-button">Send</button></form>
<script>window.sent=0; document.querySelector('form').addEventListener('submit',e=>{
e.preventDefault();window.sent++;});</script></body></html>'''


def test_preparation_timeout_browser(tmp_path):
    for name, context in [('direct', None), ('prepared', 'a' * 64)]:
        (tmp_path / f'{name}.html').write_text(
            inject_chat_ui_policy(FRONTEND, preparation_context=context), encoding='utf-8')
    result = subprocess.run(
        [shutil.which('node') or 'node', str(Path(__file__).with_name('chat_preparation_timeout.cjs')), str(tmp_path)],
        capture_output=True, text=True, timeout=180,
        env={**os.environ, 'PYTHON_DOTENV_DISABLED': '1'},
    )
    assert result.returncode == 0, result.stdout + result.stderr
