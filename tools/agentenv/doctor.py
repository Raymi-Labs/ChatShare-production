#!/usr/bin/env python3
"""Prove the agent environment is wired the way we believe it is.

Every check exists because the belief was once false: hook scripts that were
never registered, a memory saying a gate was installed, a sub-agent model name
the gateway rejects, a machine note that went stale. A check reports what it
observed; it never prints secret values.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path(os.environ.get('AGENTENV_HOME', Path.home()))
CLAUDE = HOME / '.claude'
HERE = Path(__file__).resolve().parent
SECRET_KEYS = re.compile(r'(TOKEN|KEY|SECRET|PASSWORD)$')
results = []


def report(status, name, detail=''):
    results.append((status, name, detail))


def settings():
    out = {}
    for name in ('settings.json', 'settings.local.json'):
        p = CLAUDE / name
        if p.exists():
            out[name] = json.loads(p.read_text())
    return out


def hook_commands(cfg):
    for fname, data in cfg.items():
        for event, groups in (data.get('hooks') or {}).items():
            for group in groups:
                for h in group.get('hooks', []):
                    if h.get('type') == 'command':
                        yield fname, event, group.get('matcher', ''), h['command']


def check_hook_registration(cfg):
    commands = list(hook_commands(cfg))
    referenced = set()
    for _, _, _, cmd in commands:
        for tok in shlex.split(cmd):
            p = Path(os.path.expanduser(tok))
            if p.is_absolute():
                referenced.add(p.resolve())
                if not p.exists():
                    report('FAIL', 'hook script missing', f'{cmd}')
                elif p.suffix in ('.sh', '') and not os.access(p, os.X_OK):
                    report('FAIL', 'hook script not executable', str(p))
    allowed = HERE / 'unused-hooks.txt'
    unused = {l.strip() for l in allowed.read_text().splitlines()} if allowed.exists() else set()
    hooks_dir = CLAUDE / 'hooks'
    orphans = sorted(p.name for p in hooks_dir.iterdir()
                     if p.is_file() and not p.name.startswith('.')
                     and p.resolve() not in referenced and p.name not in unused) if hooks_dir.exists() else []
    if orphans:
        report('FAIL', 'hook scripts on disk but not registered',
               f'{len(orphans)}: {", ".join(orphans)} -- register them or list them in {allowed.name}')
    else:
        report('PASS', 'every hook script is registered or explicitly unused')
    events = sorted({e for _, e, _, _ in commands})
    report('INFO', 'registered hook events', ', '.join(events) or 'none')
    return commands


def check_hook_cases(commands):
    """Fire each registered hook with a payload it must block or allow."""
    cases_file = HERE / 'hook_cases.json'
    cases = json.loads(cases_file.read_text()) if cases_file.exists() else []
    by_cmd = {c['command']: c for c in cases}
    for _fname, event, matcher, cmd in commands:
        case = by_cmd.get(cmd)
        if case is None:
            report('WARN', 'registered hook has no self-test', f'{event}[{matcher}] {cmd}')
            continue
        if case.get('side_effect'):
            report('INFO', 'hook not fired (has side effects)', f'{event} {cmd}: {case["side_effect"]}')
            continue
        for t in case['tests']:
            r = subprocess.run(cmd, shell=True, input=json.dumps(t['payload']), capture_output=True, text=True, timeout=30)
            ok = r.returncode == t['expect_exit']
            report('PASS' if ok else 'FAIL', f'hook {event} {t["name"]}',
                   f'exit {r.returncode}, expected {t["expect_exit"]}')


def check_hook_behaviour():
    script = HERE / 'test_hooks.sh'
    if not script.exists():
        report('FAIL', 'hook behaviour tests missing', str(script))
        return
    r = subprocess.run(['bash', str(script)], capture_output=True, text=True, timeout=120)
    lines = r.stdout.splitlines()
    bad = [l for l in lines if l.startswith('FAIL')]
    report('FAIL' if bad or r.returncode else 'PASS', 'registered hooks behave as tested',
           f'{len(lines) - len(bad)}/{len(lines)} cases' + ('; ' + bad[0] if bad else ''))


def check_permissions(cfg):
    deny = [d for data in cfg.values() for d in (data.get('permissions') or {}).get('deny', [])]
    need = {'git push --force': r'git push --force', 'git reset --hard': r'git reset --hard',
            '--no-verify': r'--no-verify', 'cat .env': r'cat \.env'}
    for label, pat in need.items():
        hit = any(re.search(pat, d) for d in deny)
        report('PASS' if hit else 'FAIL', f'deny rule for {label}', '' if hit else 'not present in permissions.deny')


def check_models(cfg, probe):
    env = {}
    for data in cfg.values():
        env.update(data.get('env') or {})
    names = {k: v for k, v in env.items() if k.endswith('_MODEL') or k == 'CLAUDE_CODE_SUBAGENT_MODEL'}
    bad = {k: v for k, v in names.items() if not str(v).startswith('claude-')}
    report('FAIL' if bad else 'PASS', 'model env names are claude-*',
           ', '.join(f'{k}={v}' for k, v in bad.items()))
    plaintext = sorted(k for k, v in env.items() if SECRET_KEYS.search(k) and v)
    if plaintext:
        report('WARN', 'secrets stored in plaintext settings', ', '.join(plaintext) + ' (values not shown)')
    if not probe:
        return
    base, token = env.get('ANTHROPIC_BASE_URL'), env.get('ANTHROPIC_AUTH_TOKEN')
    if not (base and token):
        report('WARN', 'model probe skipped', 'no base url or token')
        return
    for model in sorted(set(names.values())):
        body = json.dumps(dict(model=model, max_tokens=1, messages=[dict(role='user', content='ok')])).encode()
        req = urllib.request.Request(base.rstrip('/') + '/v1/messages', body, method='POST', headers={
            'content-type': 'application/json', 'anthropic-version': '2023-06-01',
            'x-api-key': token, 'authorization': 'Bearer ' + token})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                report('PASS', f'gateway serves {model}', f'HTTP {r.status}')
        except urllib.error.HTTPError as e:
            report('FAIL', f'gateway rejects {model}', f'HTTP {e.code}')
        except OSError as e:
            report('WARN', f'gateway probe for {model} failed', type(e).__name__)


def check_stale_notes():
    local = CLAUDE / 'CLAUDE.local.md'
    if local.exists() and re.search(r'DeepSeek proxy', local.read_text()):
        report('FAIL', 'CLAUDE.local.md is stale', 'still names a DeepSeek proxy; the gateway now serves claude-* only')
    memdir = CLAUDE / 'projects' / '-Users-Zhuanz' / 'memory'
    hooks_dir = CLAUDE / 'hooks'
    cfg_text = json.dumps(settings())
    if memdir.exists() and hooks_dir.exists():
        for script in hooks_dir.iterdir():
            if script.name in cfg_text or script.name.startswith('.'):
                continue
            positive = re.compile(r'已装|已注册|is installed|is registered')
            negative = re.compile(r'(NOT|not) (registered|installed)|未注册|没注册|未装|没装')
            claims = [m.name for m in memdir.glob('*.md')
                      if any(script.name in line and positive.search(line) and not negative.search(line)
                             for line in m.read_text().splitlines())]
            for m in claims:
                report('WARN', 'memory may claim an unregistered hook is active', f'{m} mentions {script.name}')


def check_plugins():
    try:
        out = subprocess.run(['claude', 'plugin', 'list'], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        report('WARN', 'could not list plugins')
        return
    ok = re.search(r'pstack@cursor-plugins\s+Version: [\d.]+\s+Scope: \w+\s+Status: ✔ enabled', out)
    report('PASS' if ok else 'FAIL', 'pstack installed and enabled')


def check_worktrees():
    spec = HERE / 'wt.py'
    if not spec.exists():
        return
    import importlib.util
    s = importlib.util.spec_from_file_location('wt', spec)
    wt = importlib.util.module_from_spec(s)
    s.loader.exec_module(wt)
    rows = wt.listing()
    stale = [r['task'] for r in rows if r['stale']]
    missing = [r['task'] for r in rows if not r['exists']]
    report('FAIL' if stale else 'PASS', f'agent worktrees older than {wt.MAX_AGE_DAYS} days', ', '.join(stale))
    if missing:
        report('WARN', 'registered worktrees missing on disk', ', '.join(missing))


def main(argv):
    probe = '--probe' in argv
    cfg = settings()
    commands = check_hook_registration(cfg)
    check_hook_cases(commands)
    check_hook_behaviour()
    check_permissions(cfg)
    check_models(cfg, probe)
    check_stale_notes()
    if '--no-plugins' not in argv:
        check_plugins()
    check_worktrees()
    width = max(len(n) for _, n, _ in results)
    for status, name, detail in results:
        print(f'{status:4}  {name.ljust(width)}  {detail}')
    fails = sum(1 for s, _, _ in results if s == 'FAIL')
    print(f'\n{fails} FAIL, {sum(1 for s, *_ in results if s == "WARN")} WARN, at {time.strftime("%Y-%m-%dT%H:%M:%S%z")}')
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
