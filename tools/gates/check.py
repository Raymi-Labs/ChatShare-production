#!/usr/bin/env python3
"""Static gates for the 11 recurring error classes.

Each automated rule must fail on a planted violation (see tests/gates). Rules
marked deferred or process in rules.json are recorded but not executed here.
"""
import ast
import json
import os
import py_compile
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RULES = json.loads((ROOT / 'tools/gates/rules.json').read_text())

SKIP_DIRS = {'.git', '.venv', 'node_modules', '__pycache__', '.claude'}


def walk(suffix):
    for dirpath, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f.endswith(suffix):
                yield Path(dirpath) / f


def rel(p):
    return str(Path(p).relative_to(ROOT))


def capacity_constants():
    """E3: seat-capacity numbers must come from one module, not be redefined."""
    pat = re.compile(r'^(PUBLIC_SEATS_UNASSIGNED|PUBLIC_SEATS_CAPACITY|SEATS_PER_ACCOUNT)\s*=\s*(\d+)', re.M)
    found = {}
    for p in walk('.py'):
        for m in pat.finditer(p.read_text(errors='replace')):
            found.setdefault(m.group(1), []).append((rel(p), int(m.group(2))))
    problems = []
    for name, defs in found.items():
        if len(defs) > 1:
            vals = sorted(set(v for _, v in defs))
            if len(vals) > 1:
                problems.append(f'{name} defined with disagreeing values: {defs}')
    return problems


def static_versions():
    """E5: a hand-typed ?v=YYYYMMDD cache buster goes stale; hash it instead."""
    pat = re.compile(r'\?v=(\d{8})')
    problems = []
    for p in list(walk('.html')) + list(walk('.js')):
        for m in pat.finditer(p.read_text(errors='replace')):
            problems.append(f'{rel(p)}: hand-typed version ?v={m.group(1)}')
    return problems


def port_literals():
    """E9: production host ports must not leak into non-deploy code."""
    allowed = ('deploy/', 'docs/', 'tools/gates/', 'carpool/deploy/')
    pat = re.compile(r'\b(60431|60561)\b')
    problems = []
    for p in walk('.py'):
        r = rel(p)
        if r.startswith(allowed) or '/tests/' in r or r.startswith('tests/'):
            continue
        for m in pat.finditer(p.read_text(errors='replace')):
            problems.append(f'{r}: production port {m.group(1)} outside deploy/')
    return problems


def import_scan():
    """E1: a first-party import whose target module is not in the tree.

    Third-party and stdlib imports are skipped; only names that look like our
    own packages (carpool, mirror, site, scripts) are checked, and a name counts
    as present if any matching .py exists.
    """
    own = {'carpool', 'mirror', 'mirror_control', 'chatshare_site', 'scripts'}
    present = {d.name for d in ROOT.rglob('*') if d.is_dir() and d.name not in SKIP_DIRS}
    present |= {f.stem for f in walk('.py')}
    problems = []
    for p in walk('.py'):
        r = rel(p)
        if not ('/tests/' in r or r.startswith(('tests/', 'scripts/'))):
            continue
        try:
            tree = ast.parse(p.read_text(errors='replace'))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            for name in names:
                top = name.split('.')[0]
                if top in own and name.split('.')[-1] not in present:
                    problems.append(f'{r}: imports missing module {name}')
    return problems


PATH_LITERAL = re.compile(
    r"""(?:^|['"(\s=])((?:tests|scripts|tools|carpool|mirror|mirror-mvp|site|deploy)/[A-Za-z0-9_./-]+\.(?:py|cjs|js|mjs|sh))(?=$|['")\s,:])""")


def _code_strings(p):
    """Text that can actually execute: string constants for Python (minus
    docstrings), non-comment lines for everything else."""
    text = p.read_text(errors='replace')
    if p.suffix != '.py':
        return [ln for ln in text.splitlines()
                if not ln.lstrip().startswith(('#', '//', '*', '/*'))]
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    docs = set()
    for node in ast.walk(tree):
        body = getattr(node, 'body', None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant):
            docs.add(id(body[0].value))
    return [' ' + n.value + ' ' for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]


def mirror_divergence():
    """E4 (retired 2026-11-27): mirror-mvp/ was merged into mirror/mirror/.

    The two mirror implementations were unified: public-benefit behaviour now
    lives behind MIRROR_PUBLIC_BENEFIT in mirror/mirror/. This gate guards the
    invariant that replaced the old divergence ledger — mirror-mvp/ must stay
    gone.
    """
    problems = []
    # Check via git ls-files rather than disk existence: worktrees leave behind
    # untracked .venv/.pytest_cache directories that should not trigger the gate.
    import subprocess
    result = subprocess.run(
        ['git', 'ls-files', 'mirror-mvp/'],
        capture_output=True, text=True, cwd=str(ROOT)
    )
    if result.stdout.strip():
        problems.append('mirror-mvp/ still exists: merge D1 removed it, it must not come back')
    return problems


def health_verdict():
    """E8: allocation-entry functions must not gate on consecutive_bad.

    consecutive_bad is a probing artefact (how many bad probes in a row), not
    a health state. Using it in eligibility/borrowable/choose logic means a
    sequence of transient probe errors can permanently block a healthy account.
    The correct gate is health state IN ('session_dead','anonymous_credential',
    'api_mismatch',...). Health-recording files are excluded.
    """
    pat_bad = re.compile(r'\bconsecutive_bad\b')
    allocation_names = re.compile(r'(eligib|borrow|allocat|pool_store|queue)', re.I)
    excluded = ('health.py', 'serviceability_view.py', 'serviceability.py',
                'health_worker.py', 'patrol_health.py', 'public_health.py',
                'breaker')
    problems = []
    for p in walk('.py'):
        r = rel(p)
        if any(ex in r for ex in excluded):
            continue
        if '/tests/' in r or r.startswith('tests/'):
            continue
        if not allocation_names.search(p.name):
            continue
        try:
            tree = ast.parse(p.read_text(errors='replace'))
        except SyntaxError:
            continue
        alloc_fns = {n.name for n in ast.walk(tree)
                     if isinstance(n, ast.FunctionDef)
                     and re.search(r'eligible|borrowable|_choose|admit|view', n.name)}
        if not alloc_fns:
            continue
        text = p.read_text(errors='replace')
        for m in pat_bad.finditer(text):
            line_no = text[:m.start()].count('\n') + 1
            problems.append(f'{r}:{line_no}: allocation function uses consecutive_bad')
    return problems


def path_refs():
    """E1: code that names a repo file by path, where no such file exists.

    Covers what an import scan cannot see: subprocess argv, test lists, shell
    lines in workflows. Comments and docstrings are ignored. A path counts as
    present if it resolves from the repo root, the referring file's directory,
    the referring file's component, or as a package path (carpool/x.py ->
    carpool/carpool/x.py).
    """
    sources = list(walk(('.py', '.cjs', '.js', '.mjs', '.sh', '.yml', '.yaml')))
    if (ROOT / 'Makefile').exists():
        sources.append(ROOT / 'Makefile')
    problems = []
    for p in sources:
        r = rel(p)
        if r.startswith('tools/gates/') or r == 'tools/test_check_architecture.py':
            continue
        if 'repair_edge.py' in r:
            continue
        if r.startswith('work/'):
            continue
        bases = (ROOT, p.parent, ROOT / r.split('/')[0])
        for chunk in _code_strings(p):
            for m in PATH_LITERAL.finditer(chunk):
                ref = m.group(1)
                if '*' in ref:
                    continue
                pkg = ROOT / ref.split('/')[0] / ref
                if not pkg.exists() and not any((b / ref).exists() for b in bases):
                    problems.append(f'{r}: names missing file {ref}')
    return sorted(set(problems))

def compile_all():
    """E2: every .py must at least compile."""
    problems = []
    for p in walk('.py'):
        try:
            py_compile.compile(str(p), doraise=True)
        except py_compile.PyCompileError as e:
            problems.append(f'{rel(p)}: {e.msg}')
    return problems


def no_vm_artifacts():
    """E10: 旧 VM 架构遗留概念禁止出现在代码里。2026-11-27 VM 清理后升为 error。"""
    patterns = ['vm2api', 'chrome-routes.json', 'VNC_PORT', 'x11vnc', 'novnc', 'websockify']
    # deploy/ and docs/ keep historical scripts; runtime/ is the actual linux-chrome
    # VNC layer (x11vnc/novnc are low-level deps, not vm2api concepts); tests/ test
    # that layer; check_architecture.py and this file contain the pattern strings
    # as rule definitions.
    skip_dirs = {'deploy', 'docs', '.git', '__pycache__', 'work', 'tests', 'runtime'}
    skip_files = {'tools/check_architecture.py', 'tools/gates/check.py',
                  'tools/tests/test_no_vm_artifacts.py'}
    problems = []
    for suffix in ('.py', '.yml', '.yaml', '.sh'):
        for p in walk(suffix):
            r = rel(p)
            if r in skip_files:
                continue
            if any(part in skip_dirs for part in Path(r).parts):
                continue
            try:
                text = p.read_text(errors='replace')
            except Exception:
                continue
            for pat in patterns:
                if pat in text:
                    problems.append(f'{r}: contains forbidden VM artifact {pat!r}')
                    break
    return problems


def route_feature_map():
    """E11: 新增用户可见路由时，Feature Map 必须有对应行。

    检查 public_web.py、app.py、web.py、entry.py、routes_*.py 中的路由装饰器
    (@app.get/@app.post/@app.route)，提取路径，校验 docs/FEATURE_MAP.md 中是否
    能找到对应提及。仅检查新增的非内部路由（不以 /internal/ /_/ /admin/ 开头的路径）。
    以 WARNING 输出，不阻断 CI——路由覆盖取决于产品决策，不能全自动判定。
    """
    route_files = [
        'site/chatshare_site/web.py',
        'site/chatshare_site/routes_auth.py',
        'carpool/carpool/public_web.py',
        'mirror/mirror/app.py',
    ]
    feature_map_path = ROOT / 'docs' / 'FEATURE_MAP.md'
    if not feature_map_path.exists():
        return []
    feature_map_text = feature_map_path.read_text(errors='replace')
    pat = re.compile(r'''@app\.(get|post|put|delete|route)\s*\(\s*['"]([^'"]+)['"]''')
    skip_prefixes = ('/internal/', '/_', '/admin', '/cdn', '/static', '/api/admin')
    problems = []
    for rel_path in route_files:
        p = ROOT / rel_path
        if not p.exists():
            continue
        try:
            text = p.read_text(errors='replace')
        except Exception:
            continue
        for m in pat.finditer(text):
            route = m.group(2)
            if any(route.startswith(pfx) for pfx in skip_prefixes):
                continue
            if '{' in route:
                # strip path params for matching
                base = route.split('{')[0].rstrip('/')
            else:
                base = route.rstrip('/') or '/'
            if base and base not in ('/', '') and base not in feature_map_text:
                problems.append(f'{rel_path}: route {route!r} not mentioned in FEATURE_MAP.md')
    return problems


CHECKS = {
    'capacity_constants': capacity_constants,
    'static_versions': static_versions,
    'port_literals': port_literals,
    'import_scan': import_scan,
    'mirror_divergence': mirror_divergence,
    'health_verdict': health_verdict,
    'path_refs': path_refs,
    'compileall': compile_all,
    'no_vm_artifacts': no_vm_artifacts,
    'route_feature_map': route_feature_map,
}


def main():
    wanted = [a for a in sys.argv[1:] if not a.startswith('--')] or list(CHECKS)
    ratchet = '--ratchet' in sys.argv
    baseline_path = ROOT / 'tools/gates/baseline.json'
    baseline = json.loads(baseline_path.read_text()) if baseline_path.exists() else {}
    failed = 0
    for name in wanted:
        problems = CHECKS[name]()
        known = set(baseline.get(name, []))
        fresh = [x for x in problems if x not in known]
        if fresh:
            failed += 1
            print(f'FAIL {name}: {len(fresh)} new')
            for x in fresh[:20]:
                print(f'  {x}')
        else:
            print(f'PASS {name}' + (f' ({len(problems)} baselined)' if problems else ''))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
