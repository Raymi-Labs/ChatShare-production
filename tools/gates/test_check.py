"""Every automated gate must fail on a planted violation of its error class."""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('check', Path(__file__).with_name('check.py'))
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

PLANTED = {
    # E1 import_scan
    'scripts/dead_import.py': 'import carpool.this_module_was_deleted\n',
    # E1 path_refs
    'scripts/runner.py': "CMD = ['python', '-m', 'pytest', 'tests/test_was_deleted.py']\n",
    # E2 compileall
    'scripts/broken.py': 'def f(:\n    pass\n',
    # E3 capacity_constants
    'pkg/capacity_a.py': 'PUBLIC_SEATS_UNASSIGNED = 5\n',
    'pkg/capacity_b.py': 'PUBLIC_SEATS_CAPACITY = 6\n',
    # E4 mirror_divergence (com-only file not in known list)
    'mirror/mirror/e4_new_file.py': 'def foo(): pass\n',
    # E5 static_versions
    'site/templates/page.html': '<link rel="stylesheet" href="/static/x.css?v=20261126">\n',
    # E8 health_verdict — file name must match allocation_names pattern
    'mirror-mvp/mirror/eligible_pool.py': 'def eligible(): return consecutive_bad > 0\n',
    # E9 port_literals
    'pkg/wrong_port.py': 'MIRROR_PORT = 60431\n',
    # support files
    'carpool/__init__.py': '',
}

CASES = {
    'import_scan': 'carpool.this_module_was_deleted',
    'path_refs': 'tests/test_was_deleted.py',
    'compileall': 'SyntaxError',
    'capacity_constants': 'capacity constants disagree',
    'mirror_divergence': 'e4_new_file.py',
    'static_versions': '?v=20261126',
    'health_verdict': 'consecutive_bad',
    'port_literals': 'production port 60431',
}


@pytest.fixture
def planted(tmp_path, monkeypatch):
    for rel, text in PLANTED.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    # mirror_divergence needs the known-list file to exist (empty = no known divergences)
    (tmp_path / 'docs').mkdir(exist_ok=True)
    (tmp_path / 'docs/mirror_divergence_known.txt').write_text('# empty\n')
    monkeypatch.setattr(check, 'ROOT', tmp_path)
    return tmp_path


def test_every_check_has_a_planted_case():
    assert set(CASES) == set(check.CHECKS)


@pytest.mark.parametrize('name', sorted(CASES))
def test_check_fails_on_planted_violation(planted, name):
    assert any(CASES[name] in p for p in check.CHECKS[name]())


@pytest.mark.parametrize('name', sorted(CASES))
def test_check_is_quiet_on_a_clean_tree(tmp_path, monkeypatch, name):
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/ok.py').write_text("import json\nCMD = ['tests/missing.txt']\n")
    (tmp_path / 'docs').mkdir()
    (tmp_path / 'docs/mirror_divergence_known.txt').write_text('# empty\n')
    monkeypatch.setattr(check, 'ROOT', tmp_path)
    assert check.CHECKS[name]() == []


def test_comments_and_docstrings_do_not_count_as_references(tmp_path, monkeypatch):
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/doc.py').write_text('"""See tests/gone.py."""\n# tests/gone2.py\nX = 1\n')
    (tmp_path / 'docs').mkdir()
    (tmp_path / 'docs/mirror_divergence_known.txt').write_text('# empty\n')
    monkeypatch.setattr(check, 'ROOT', tmp_path)
    assert check.path_refs() == []
