import importlib.util
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('wt', Path(__file__).with_name('wt.py'))
wt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wt)


def run(cwd, *cmd):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(wt, 'STATE', tmp_path / 'state')
    monkeypatch.setattr(wt, 'WT_ROOT', tmp_path / 'wts')
    monkeypatch.setattr(wt, 'CRED_DIR', tmp_path / 'creds')
    origin = tmp_path / 'origin.git'
    run(tmp_path, 'git', 'init', '-q', '--bare', '-b', 'main', str(origin))
    work = tmp_path / 'work'
    run(tmp_path, 'git', 'clone', '-q', str(origin), str(work))
    for k, v in (('user.email', 't@example.invalid'), ('user.name', 't')):
        run(work, 'git', 'config', k, v)
    (work / 'a.txt').write_text('remote\n')
    run(work, 'git', 'add', 'a.txt'); run(work, 'git', 'commit', '-qm', 'base'); run(work, 'git', 'push', '-q', 'origin', 'main')
    return work


def test_worktree_starts_from_remote_not_local_uncommitted_state(repo):
    (repo / 'a.txt').write_text('local uncommitted\n')
    (repo / 'b.txt').write_text('local only\n')
    env = wt.new(repo, 'task-one', 'origin/main')
    path = Path(env['path'])
    assert (path / 'a.txt').read_text() == 'remote\n'
    assert not (path / 'b.txt').exists()
    assert env['branch'] == 'agent/task-one'


def test_local_base_is_refused(repo):
    with pytest.raises(wt.Refused, match='remote ref'):
        wt.new(repo, 'task-one', 'main')


def test_each_worktree_gets_its_own_ports_and_data(repo):
    a = wt.new(repo, 'task-a', 'origin/main')
    b = wt.new(repo, 'task-b', 'origin/main')
    assert a['ports'] != b['ports'] and a['data_dir'] != b['data_dir']
    assert set(range(a['ports'][0], a['ports'][1] + 1)).isdisjoint(range(b['ports'][0], b['ports'][1] + 1))


def test_env_file_never_appears_as_a_change(repo):
    env = wt.new(repo, 'task-one', 'origin/main')
    assert wt.git(env['path'], 'status', '--porcelain') == ''


def test_done_refuses_to_lose_uncommitted_or_unpushed_work(repo):
    env = wt.new(repo, 'task-one', 'origin/main')
    path = Path(env['path'])
    (path / 'a.txt').write_text('edit\n')
    with pytest.raises(wt.Refused, match='uncommitted'):
        wt.done(repo, 'task-one')
    run(path, 'git', 'commit', '-qam', 'edit')
    with pytest.raises(wt.Refused, match='not on any origin branch'):
        wt.done(repo, 'task-one')
    run(path, 'git', 'push', '-q', 'origin', 'agent/task-one')
    assert wt.done(repo, 'task-one') == []
    assert not path.exists() and not Path(env['data_dir']).exists()


def test_abandon_discards_and_frees_the_slot(repo):
    env = wt.new(repo, 'task-one', 'origin/main')
    (Path(env['path']) / 'a.txt').write_text('edit\n')
    assert wt.done(repo, 'task-one', abandon=True) == ['uncommitted changes']
    again = wt.new(repo, 'task-two', 'origin/main')
    assert again['ports'] == env['ports']


def test_stale_worktrees_are_flagged(repo):
    wt.new(repo, 'task-old', 'origin/main', now=1_000_000)
    rows = wt.listing(now=1_000_000 + 8 * 86400)
    assert rows[0]['stale'] is True


def test_lease_is_exclusive_and_expires(repo):
    wt.lease('acquire', 'acceptance-site', 'a', ttl=60, now=100)
    with pytest.raises(wt.Refused, match='held by a'):
        wt.lease('acquire', 'acceptance-site', 'b', now=120)
    with pytest.raises(wt.Refused, match='held by a'):
        wt.lease('release', 'acceptance-site', 'b', now=120)
    assert wt.lease('acquire', 'acceptance-site', 'b', now=161)['holder'] == 'b'


def test_credential_returns_path_and_rejects_loose_permissions(repo):
    wt.CRED_DIR.mkdir(parents=True)
    with pytest.raises(wt.Refused, match='not provisioned'):
        wt.credential('github-token')
    f = wt.CRED_DIR / 'github-token'
    f.write_text('secret')
    f.chmod(0o644)
    with pytest.raises(wt.Refused, match='readable by others'):
        wt.credential('github-token')
    f.chmod(0o600)
    assert wt.credential('github-token') == str(f)


def _commit(repo, name, text):
    (repo / name).write_text(text)
    run(repo, 'git', 'add', name)
    run(repo, 'git', 'commit', '-qm', text)


def test_merge_refuses_without_the_lease(repo):
    env = wt.new(repo, 'merge-one', 'origin/main')
    with pytest.raises(wt.Refused, match='does not hold the main-merge lease'):
        wt.merge(env['path'], 'agent-a', check=False, now=1_000_000)


def test_merge_refuses_when_not_based_on_latest_main(repo):
    env = wt.new(repo, 'merge-two', 'origin/main')
    wt.lease('acquire', 'main-merge', 'agent-a', now=1_000_000)
    _commit(repo, 'c.txt', 'main moved on')
    run(repo, 'git', 'push', '-q', 'origin', 'main')
    with pytest.raises(wt.Refused, match='not based on the latest origin/main'):
        wt.merge(env['path'], 'agent-a', check=False, now=1_000_000)
    wt.lease('release', 'main-merge', 'agent-a', now=1_000_000)


def test_merge_refuses_with_uncommitted_changes(repo):
    env = wt.new(repo, 'merge-three', 'origin/main')
    wt.lease('acquire', 'main-merge', 'agent-b', now=2_000_000)
    (Path(env['path']) / 'd.txt').write_text('dirty')
    with pytest.raises(wt.Refused, match='uncommitted changes'):
        wt.merge(env['path'], 'agent-b', check=False, now=2_000_000)
    wt.lease('release', 'main-merge', 'agent-b', now=2_000_000)
