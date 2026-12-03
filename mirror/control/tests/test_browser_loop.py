import importlib.util
from pathlib import Path
import sys
import pytest


def test_browser_worker_cannot_consume_lifecycle_jobs():
    root = Path(__file__).resolve().parents[1] / 'worker'
    sys.path.insert(0, str(root))
    try:
        spec = importlib.util.spec_from_file_location('browser_loop_test', root / 'browser_loop.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        kinds = module.browser_kinds({})
        assert 'chrome.st' in kinds
        assert kinds and all(k.startswith('chrome.') for k in kinds)
        with pytest.raises(ValueError, match='must_not_have_slot_controller'):
            module.browser_kinds({'slot_controller': {'enabled': True}})
    finally:
        sys.path.remove(str(root))
