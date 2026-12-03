"""IR-01 denial UX against actual injected policy in background headful Chrome."""
from pathlib import Path
import os
import shutil
import subprocess

from gateway.chat_ui_policy import inject_chat_ui_policy


FRONTEND = '''<!doctype html><html><head><meta charset="utf-8"></head><body>
<div id="prompt-textarea" contenteditable="true" role="textbox">保留这份事故恢复草稿</div>
<button id="composer-submit-button" data-testid="send-button">Send</button>
</body></html>'''


def test_history_rate_limit_browser(tmp_path):
    (tmp_path / 'index.html').write_text(inject_chat_ui_policy(FRONTEND), encoding='utf-8')
    result = subprocess.run(
        [shutil.which('node') or 'node', str(Path(__file__).with_name('incident_recovery_browser.cjs')), str(tmp_path)],
        capture_output=True, text=True, timeout=90,
        env={**os.environ, 'PYTHON_DOTENV_DISABLED': '1'},
    )
    assert result.returncode == 0, result.stdout + result.stderr
