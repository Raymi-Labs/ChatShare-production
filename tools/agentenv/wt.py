#!/usr/bin/env python3
"""One isolated worktree per agent task; shared credentials and leased resources.

Rules enforced here (each is a past failure):
- A worktree starts only from a freshly fetched remote ref, never local state,
  so its diff cannot silently revert work it never saw.
- Every worktree gets its own port block and data dir.
- Credentials are referenced by path, never copied into a worktree or printed.
- Scarce shared resources are borrowed through expiring leases.
- A worktree is removed only when nothing in it is uncommitted or unpushed.
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

STATE = Path(os.environ.get('AGENTENV_STATE', Path.home() / '.local/state/agentenv'))
WT_ROOT = Path(os.environ.get('AGENTENV_WT_ROOT', Path.home() / 'agent-worktrees'))
CRED_DIR = Path(os.environ.get('AGENTENV_CRED_DIR', Path.home() / '.config/agentenv/credentials'))
PORT_BASE, PORT_BLOCK, PORT_SLOTS = 62000, 20, 100
MAX_AGE_DAYS = 7
NAME = re.compile(r'^[a-z0-9][a-z0-9-]{1,40}$')


class Refused(Exception):
    pass


def git(repo, *args, check=True):
    r = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True)
    if check and r.returncode:
        raise Refused(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


@contextlib.contextmanager
def registry(name):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = STATE / f'{name}.json'
    with open(STATE / f'{name}.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text()) if path.exists() else {}
        yield data
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
        os.replace(tmp, path)


def new(repo, task, base, now=None):
    if not NAME.match(task):
        raise Refused('task name: lowercase letters, digits, dashes')
    if not base.startswith('origin/'):
        raise Refused('base must be a remote ref such as origin/main; local state is never a base')
    repo = Path(git(repo, 'rev-parse', '--show-toplevel'))
    git(repo, 'fetch', '--quiet', 'origin')
    sha = git(repo, 'rev-parse', '--verify', base + '^{commit}')
    path = WT_ROOT / repo.name / task
    branch = f'agent/{task}'
    with registry('worktrees') as reg:
        key = f'{repo}::{task}'
        if key in reg:
            raise Refused(f'task {task} already has a worktree at {reg[key]["path"]}')
        used = {v['slot'] for v in reg.values()}
        slot = next((i for i in range(PORT_SLOTS) if i not in used), None)
        if slot is None:
            raise Refused('no free port block; finish or abandon a worktree first')
        path.parent.mkdir(parents=True, exist_ok=True)
        git(repo, 'worktree', 'add', '-b', branch, str(path), sha)
        data = STATE / 'data' / repo.name / task
        data.mkdir(parents=True, exist_ok=True, mode=0o700)
        env = dict(task=task, repo=str(repo), branch=branch, base=base, base_sha=sha,
                   ports=[PORT_BASE + slot * PORT_BLOCK, PORT_BASE + slot * PORT_BLOCK + PORT_BLOCK - 1],
                   data_dir=str(data), credentials_dir=str(CRED_DIR))
        (path / '.agentenv.json').write_text(json.dumps(env, indent=1))
        exclude = Path(git(repo, 'rev-parse', '--git-common-dir'))
        exclude = (exclude if exclude.is_absolute() else repo / exclude) / 'info' / 'exclude'
        exclude.parent.mkdir(exist_ok=True)
        if '.agentenv.json' not in (exclude.read_text() if exclude.exists() else ''):
            with exclude.open('a') as f:
                f.write('\n.agentenv.json\n')
        reg[key] = dict(path=str(path), slot=slot, created=now or int(time.time()), **env)
    return env | dict(path=str(path))


def _unsafe(entry):
    """Why removing this worktree would lose work; empty when safe."""
    path = entry['path']
    if not Path(path).exists():
        return []
    reasons = []
    if git(path, 'status', '--porcelain'):
        reasons.append('uncommitted changes')
    git(path, 'fetch', '--quiet', 'origin', check=False)
    unpushed = git(path, 'rev-list', '--count', 'HEAD', '--not', '--remotes=origin')
    if unpushed != '0':
        reasons.append(f'{unpushed} commit(s) not on any origin branch')
    return reasons


def done(repo, task, abandon=False):
    repo = Path(git(repo, 'rev-parse', '--show-toplevel'))
    with registry('worktrees') as reg:
        key = f'{repo}::{task}'
        entry = reg.get(key)
        if not entry:
            raise Refused(f'no registered worktree for {task}')
        reasons = _unsafe(entry)
        if reasons and not abandon:
            raise Refused('refusing to remove: ' + '; '.join(reasons) + ' (push it, or pass --abandon)')
        if Path(entry['path']).exists():
            git(repo, 'worktree', 'remove', *(['--force'] if abandon else []), entry['path'])
        git(repo, 'worktree', 'prune')
        if abandon or git(repo, 'branch', '--list', entry['branch']):
            git(repo, 'branch', '-D' if abandon else '-d', entry['branch'], check=False)
        shutil.rmtree(entry['data_dir'], ignore_errors=True)
        del reg[key]
    return reasons


def listing(now=None):
    now = now or int(time.time())
    with registry('worktrees') as reg:
        rows = []
        for e in reg.values():
            age = (now - e['created']) / 86400
            rows.append(dict(task=e['task'], path=e['path'], ports=e['ports'],
                             age_days=round(age, 1), stale=age > MAX_AGE_DAYS,
                             exists=Path(e['path']).exists()))
        return rows


def lease(action, resource, holder='', ttl=1800, now=None):
    now = now or int(time.time())
    with registry('leases') as reg:
        cur = reg.get(resource)
        if cur and cur['until'] <= now:
            cur = None
            reg.pop(resource, None)
        if action == 'status':
            return cur
        if not holder:
            raise Refused('--holder is required')
        if action == 'acquire':
            if cur and cur['holder'] != holder:
                raise Refused(f'{resource} is held by {cur["holder"]} for {cur["until"] - now}s more')
            reg[resource] = dict(holder=holder, since=now, until=now + ttl)
            return reg[resource]
        if action == 'release':
            if cur and cur['holder'] != holder:
                raise Refused(f'{resource} is held by {cur["holder"]}, not {holder}')
            reg.pop(resource, None)
            return None
    raise Refused(f'unknown lease action {action}')



def merge(repo, holder, check=True, now=None, worktree=None):
    """Land the current branch on main. Refuses unless three things hold.

    The caller holds the main-merge lease, the worktree is based on the freshly
    fetched origin/main with nothing uncommitted, and `make check` passes. This
    is the only path allowed to push main; a bare `git push origin main` is
    blocked by the destructive-guard hook.

    `worktree` is the path to the actual worktree checkout. When omitted, `repo`
    is used for both the git operations and make check. Pass it explicitly when
    the worktree is not the same directory as the bare repo root.
    """
    repo = Path(git(repo, 'rev-parse', '--show-toplevel'))
    wt = Path(worktree) if worktree else repo
    held = lease('status', 'main-merge', now=now)
    if held is None or held['holder'] != holder:
        raise Refused(f'{holder} does not hold the main-merge lease; acquire it first')
    git(repo, 'fetch', '--quiet', 'origin')
    head = git(wt, 'rev-parse', 'HEAD')
    main = git(repo, 'rev-parse', 'origin/main')
    ancestor = subprocess.run(
        ['git', '-C', str(wt), 'merge-base', '--is-ancestor', main, 'HEAD'])
    if ancestor.returncode != 0:
        raise Refused('branch is not based on the latest origin/main; rebase first')
    if git(wt, 'status', '--porcelain'):
        raise Refused('uncommitted changes; commit or stash before merging')
    if check:
        r = subprocess.run(['make', 'check'], cwd=wt)
        if r.returncode:
            raise Refused('make check failed; fix it before merging')
    git(wt, 'push', 'origin', f'{head}:refs/heads/main')
    return dict(merged=head, main=main, holder=holder)


def credential(name):
    """Path to a shared credential file. The value is never read or printed."""
    if not NAME.match(name):
        raise Refused('credential name: lowercase letters, digits, dashes')
    path = CRED_DIR / name
    if not path.exists():
        raise Refused(f'credential {name} is not provisioned; ask the user')
    if path.stat().st_mode & 0o077:
        raise Refused(f'credential {name} is readable by others; chmod 600 it first')
    return str(path)


def main(argv=None):
    p = argparse.ArgumentParser(prog='wt')
    sub = p.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('new'); a.add_argument('task'); a.add_argument('--repo', default='.'); a.add_argument('--base', default='origin/main')
    a = sub.add_parser('done'); a.add_argument('task'); a.add_argument('--repo', default='.'); a.add_argument('--abandon', action='store_true')
    sub.add_parser('list')
    a = sub.add_parser('lease'); a.add_argument('action', choices=['acquire', 'release', 'status']); a.add_argument('resource'); a.add_argument('--holder', default=''); a.add_argument('--ttl', type=int, default=1800)
    a = sub.add_parser('merge')
    a.add_argument('--repo', default='.')
    a.add_argument('--worktree', default=None, help='path to the actual worktree checkout (when different from repo)')
    a.add_argument('--holder', required=True)
    a.add_argument('--skip-check', action='store_true', help='tests only')
    a = sub.add_parser('cred'); a.add_argument('name')
    args = p.parse_args(argv)
    try:
        if args.cmd == 'new':
            out = new(args.repo, args.task, args.base)
        elif args.cmd == 'done':
            out = dict(removed=args.task, discarded=done(args.repo, args.task, args.abandon))
        elif args.cmd == 'list':
            out = listing()
        elif args.cmd == 'lease':
            out = lease(args.action, args.resource, args.holder, args.ttl)
        elif args.cmd == 'merge':
            out = merge(args.repo, args.holder, check=not args.skip_check, worktree=args.worktree)
        else:
            out = credential(args.name)
    except Refused as e:
        print(f'refused: {e}', file=sys.stderr)
        return 2
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
