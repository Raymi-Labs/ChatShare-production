"""단위테스트: no_vm_artifacts gate."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'gates'))
from check import no_vm_artifacts


def test_file_containing_vm_artifact_is_reported(tmp_path, monkeypatch):
    bad = tmp_path / 'bad.py'
    bad.write_text('config.get("vm2api", {})\n')
    # Point ROOT at a temp dir containing only this one file so the gate
    # only scans what we control.
    import check as check_mod
    orig_root = check_mod.ROOT
    monkeypatch.setattr(check_mod, 'ROOT', tmp_path)
    try:
        problems = no_vm_artifacts()
    finally:
        monkeypatch.setattr(check_mod, 'ROOT', orig_root)
    assert problems, "expected at least one problem for a file containing 'vm2api'"


def test_clean_file_reports_nothing(tmp_path, monkeypatch):
    good = tmp_path / 'good.py'
    good.write_text('config.get("chrome_pool", {})\n')
    import check as check_mod
    orig_root = check_mod.ROOT
    monkeypatch.setattr(check_mod, 'ROOT', tmp_path)
    try:
        problems = no_vm_artifacts()
    finally:
        monkeypatch.setattr(check_mod, 'ROOT', orig_root)
    assert problems == [], f"expected no problems, got: {problems}"
