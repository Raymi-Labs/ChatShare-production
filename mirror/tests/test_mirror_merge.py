"""D1 验收测试：两份 mirror 合并后的不变式。

四个场景：
1. mirror/mirror/config.py 存在且可 import
2. MIRROR_PUBLIC_BENEFIT=1 时 settings.public_benefit==True 且 quota_off=='all'
3. MIRROR_PUBLIC_BENEFIT=0 时 settings.public_benefit==False
4. mirror-mvp/ 目录不存在
"""
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIRROR_SRC = ROOT / 'mirror'


def _load_settings(env: dict):
    """Call load_settings inside an env overlay, restore on exit."""
    saved = {k: os.environ.get(k) for k in env}
    for k, v in env.items():
        os.environ[k] = v
    try:
        import importlib
        if str(MIRROR_SRC) not in sys.path:
            sys.path.insert(0, str(MIRROR_SRC))
        if 'mirror.config' in sys.modules:
            mod = importlib.reload(sys.modules['mirror.config'])
        else:
            import mirror.config as mod
        return mod.load_settings()
    finally:
        for k, orig in saved.items():
            if orig is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = orig


def test_config_importable():
    config_path = MIRROR_SRC / 'mirror' / 'config.py'
    assert config_path.exists(), f"config.py missing at {config_path}"
    if str(MIRROR_SRC) not in sys.path:
        sys.path.insert(0, str(MIRROR_SRC))
    import mirror.config  # noqa: F401


def test_public_benefit_on():
    env = {
        'MIRROR_PUBLIC_BENEFIT': '1',
        'MIRROR_CARPOOL': 'http://localhost:9999',
        'MIRROR_CARPOOL_KEY': 'testkey-aaaabbbbccccdddd',
    }
    s = _load_settings(env)
    assert s.public_benefit is True
    assert s.quota_off == 'all'


def test_public_benefit_off():
    env = {
        'MIRROR_PUBLIC_BENEFIT': '0',
        'MIRROR_CARPOOL': 'http://localhost:9999',
        'MIRROR_CARPOOL_KEY': 'testkey-aaaabbbbccccdddd',
    }
    s = _load_settings(env)
    assert s.public_benefit is False


def test_mirror_mvp_absent():
    import subprocess
    result = subprocess.run(
        ['git', 'ls-files', 'mirror-mvp/'],
        capture_output=True, text=True, cwd=str(ROOT)
    )
    tracked = result.stdout.strip()
    assert not tracked, f"mirror-mvp/ still tracked in git:\n{tracked}"
