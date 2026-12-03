"""Work gestures and persisted mode must not bypass the shared Chat-only UI."""
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from gateway.chat_ui_policy import inject_chat_ui_policy

FRONTEND = '''<html><head><meta charset="utf-8"><script>window.startMode=document.cookie.split('; ').find(x=>x.startsWith('oai-chat-surface-mode='))?.split('=')[1];</script></head><body><div role="radiogroup" tabindex="0" style="padding:10px;width:300px"><button role="radio" aria-checked="true" data-tpp-toggle-value="chatgpt" style="width:120px;height:40px">聊天</button><button role="radio" aria-checked="false" data-tpp-toggle-value="work" style="width:120px;height:40px">工作<span style="position:absolute;clip:rect(0,0,0,0)">需要升级</span></button></div><textarea></textarea><script>window.workTransitions=0;const g=document.querySelector('[role=radiogroup]');let down=false;g.addEventListener('pointerdown',()=>down=true);g.addEventListener('pointerup',()=>{if(down)window.workTransitions++;down=false});g.addEventListener('keydown',e=>{if(e.key==='ArrowRight')window.workTransitions++});</script></body></html>'''

@pytest.mark.skipif(sys.platform != 'darwin', reason='Background headful regression uses the macOS launcher')
def test_work_surface_recovery_and_all_switch_paths(tmp_path):
    launcher = Path.home() / '.codex/skills/playwright-skill/lib/background-browser.cjs'
    if not launcher.exists():
        pytest.skip('Background headful Playwright launcher is not installed')
    document = tmp_path / 'surface.html'
    document.write_text(inject_chat_ui_policy(FRONTEND), encoding='utf-8')
    runner = Path(__file__).with_name('work_surface_recovery_browser.cjs')
    result = subprocess.run([shutil.which('node') or 'node', str(runner), str(document)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
