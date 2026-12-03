from pathlib import Path
import shutil
import subprocess
import sys
import pytest
from gateway.chat_ui_policy import _QUOTA_SCRIPT

@pytest.mark.skipif(sys.platform != 'darwin', reason='Uses the macOS background headful launcher')
def test_quota_exhaustion_preserves_draft_and_restores_native_control(tmp_path):
    path=tmp_path/'quota.html'
    path.write_text('<html><head><meta charset="utf-8"><script>'+_QUOTA_SCRIPT+'</script></head><body>'
        '<form><textarea id="prompt-textarea">existing draft</textarea></form>'
        '<div data-composer-plugin-impression-id="connector_openai_deep_research">'
        '<div tabindex="0" title="native-title">深度研究</div></div>'
        '<script>window.activations=0;document.querySelector("[tabindex]").onclick=()=>window.activations++;</script></body></html>')
    result=subprocess.run([shutil.which('node'),'tests/feature_quota_browser.cjs',str(path)],
        cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,timeout=45)
    assert result.returncode==0,result.stdout+result.stderr
    assert 'QUOTA_UI_PASSED' in result.stdout
