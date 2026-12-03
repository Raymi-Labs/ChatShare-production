"""A zero-byte core stylesheet must recover without reloading the conversation."""
from pathlib import Path
import shutil
import subprocess
import sys
import pytest

@pytest.mark.skipif(sys.platform != 'darwin',reason='macOS background headful launcher')
def test_empty_stylesheet_recovery_is_bounded_and_healthy_pages_do_not_retry():
    r=subprocess.run([shutil.which('node'),'tests/chat_stylesheet_recovery_browser.cjs'],
                     cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,timeout=45)
    assert r.returncode==0,r.stdout+r.stderr
    assert 'STYLESHEET_RECOVERY_PASSED' in r.stdout
