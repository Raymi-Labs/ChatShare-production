"""A canceled native navigation must not permanently disable trial/Chat entry."""
from pathlib import Path
import shutil
import subprocess
import sys
import pytest


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS background headful launcher')
def test_canceled_chat_navigation_can_be_retried():
    result = subprocess.run(
        [shutil.which('node'), 'tests/chat_entry_recovery_browser.cjs'],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'ENTRY_RECOVERY_PASSED' in result.stdout
