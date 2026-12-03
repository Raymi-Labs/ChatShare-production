"""PB14: two real OS processes cannot own the same scheduling lock."""
import os
import subprocess
import sys

import pytest


def test_real_process_ownership_excludes_other_runtime_and_releases(tmp_path):
    from mirror_control.public_pool_guard import PoolBusy, PoolGuard
    path = tmp_path / 'pool.lock'
    command = [sys.executable, '-c',
        'from mirror_control.public_pool_guard import PoolGuard; import sys; '
        'g=PoolGuard(sys.argv[1],"commercial");g.acquire();print("ready",flush=True);sys.stdin.read();g.close()', str(path)]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == 'ready'
        with pytest.raises(PoolBusy):
            PoolGuard(path, 'public').acquire()
        process.stdin.close()
        assert process.wait(timeout=5) == 0
        guard = PoolGuard(path, 'public')
        guard.acquire()
        with pytest.raises(PoolBusy):
            PoolGuard(path, 'commercial').acquire()
        guard.close()
        next_guard = PoolGuard(path, 'commercial')
        next_guard.acquire()
        next_guard.close()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_exec_retains_lock_and_crash_allows_verified_takeover(tmp_path):
    from mirror_control.public_pool_guard import PoolBusy, PoolGuard
    path = tmp_path / 'shared.lock'
    process = subprocess.Popen([sys.executable, '-m', 'mirror_control.public_pool_guard',
        '--lock', str(path), '--owner', 'public', '--', sys.executable, '-c',
        'import sys;print("service-ready",flush=True);sys.stdin.read()'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == 'service-ready'
        with pytest.raises(PoolBusy):
            PoolGuard(path, 'commercial').acquire()
        process.kill()
        process.wait(timeout=5)
        rollback = PoolGuard(path, 'commercial')
        rollback.acquire()
        rollback.close()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        process.stdin.close()
        process.stdout.close()


def test_guard_refuses_symlink_instead_of_touching_target(tmp_path):
    from mirror_control.public_pool_guard import PoolGuard
    target = tmp_path / 'untouched'
    target.write_text('must stay')
    link = tmp_path / 'lock'
    link.symlink_to(target)
    with pytest.raises(OSError):
        PoolGuard(link, 'public').acquire()
    assert target.read_text() == 'must stay'


def test_worker_child_keeps_pool_fenced_after_parent_crash(tmp_path):
    from mirror_control.public_pool_guard import PoolBusy, PoolGuard
    path = tmp_path / 'children.lock'
    ready = tmp_path / 'ready'
    parent = subprocess.Popen([sys.executable, '-m', 'mirror_control.public_pool_guard',
        '--lock', str(path), '--owner', 'public', '--', sys.executable, '-c',
        'import subprocess,sys,time;from mirror_control.public_pool_guard import inherited_fds;'
        'p=subprocess.Popen([sys.executable,"-c","import pathlib,sys,time;pathlib.Path(sys.argv[1]).write_text(str(__import__(\'os\').getpid()));time.sleep(30)",sys.argv[1]],pass_fds=inherited_fds());'
        'print("started",flush=True);time.sleep(30)', str(ready)], stdout=subprocess.PIPE, text=True)
    child_pid = None
    try:
        assert parent.stdout.readline().strip() == 'started'
        import time
        for _ in range(100):
            if ready.exists():
                child_pid = int(ready.read_text())
                break
            time.sleep(.01)
        assert child_pid
        parent.kill()
        parent.wait(timeout=5)
        with pytest.raises(PoolBusy):
            PoolGuard(path, 'commercial').acquire()
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        parent.stdout.close()
        if child_pid:
            import signal
            os.kill(child_pid, signal.SIGTERM)


def _hold_transferred_lock(handle, ready, release):
    fd = handle.detach()
    try:
        ready.set()
        release.wait(10)
    finally:
        os.close(fd)


def test_spawned_browser_job_retains_transferred_lock(tmp_path):
    import multiprocessing
    from multiprocessing.reduction import DupFd

    from mirror_control.public_pool_guard import PoolBusy, PoolGuard
    guard = PoolGuard(tmp_path / 'spawn.lock', 'public')
    guard.acquire()
    context = multiprocessing.get_context('spawn')
    ready, release = context.Event(), context.Event()
    child = context.Process(target=_hold_transferred_lock, args=(DupFd(guard.fd), ready, release))
    child.start()
    try:
        assert ready.wait(5)
        guard.close()
        with pytest.raises(PoolBusy):
            PoolGuard(tmp_path / 'spawn.lock', 'commercial').acquire()
        release.set()
        child.join(5)
        assert child.exitcode == 0
        rollback = PoolGuard(tmp_path / 'spawn.lock', 'commercial')
        rollback.acquire()
        rollback.close()
    finally:
        guard.close()
        if child.is_alive():
            child.kill()
            child.join(5)
