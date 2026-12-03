"""IR-05 actual injected policy, synthetic history failure, background headful Chrome."""
from pathlib import Path
import os
import shutil
import subprocess
from gateway.chat_ui_policy import inject_chat_ui_policy

HTML = '''<!doctype html><html><head><meta charset="utf-8"></head><body>
<div id="root"><main><div id="prompt-textarea" contenteditable="true">不自动发送</div>
<button id="composer-submit-button" data-testid="send-button">Send</button></main></div>
</body></html>'''


def test_history_recovery_browser(tmp_path):
    (tmp_path / 'index.html').write_text(inject_chat_ui_policy(HTML), encoding='utf-8')
    result = subprocess.run([shutil.which('node') or 'node',
        str(Path(__file__).with_name('history_recovery_browser.cjs')), str(tmp_path)],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, 'PYTHON_DOTENV_DISABLED': '1'})
    assert result.returncode == 0, result.stdout + result.stderr
