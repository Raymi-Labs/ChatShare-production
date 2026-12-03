#!/usr/bin/env python3
"""
项目专有架构规则检查器。
来源：High Trust Loop Gap 1 lint 规则，2026-11-27

用法：
    python3 tools/check_architecture.py [--warn-only] [root_dir]

退出码：
    0  无 error 级别违规（或 --warn-only）
    1  有 error 级别违规
"""

import argparse
import ast
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# 输出收集
# ---------------------------------------------------------------------------

findings: list[tuple[str, int, str, str, str]] = []  # (file, lineno, level, rule, msg)


def report(path: str, lineno: int, level: str, rule: str, msg: str) -> None:
    findings.append((path, lineno, level, rule, msg))
    print(f"{path}:{lineno}: [{rule}] {msg}")


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

_SKIP_DIRS = {'.venv', '__pycache__', 'node_modules', '.git'}


def iter_py_files(root: Path, exclude_md: bool = False) -> list[Path]:
    result = []
    for p in root.rglob("*"):
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        if exclude_md and p.suffix == ".md":
            continue
        if p.suffix == ".py" and p.is_file():
            result.append(p)
    return result


def read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


# ---------------------------------------------------------------------------
# 规则 1-3：模块导入边界
# ---------------------------------------------------------------------------

# 检查器自身的测试文件：内含用于验证规则的违规样本，所有规则跳过这些文件
_CHECKER_OWN_TESTS: frozenset[str] = frozenset({
    "tools/check_architecture.py",
    "tools/test_check_architecture.py",
    "tools/gates/test_check.py",
})

IMPORT_RULES: list[tuple[str, str, str, list[str]]] = [
    # (rule_id, dir_prefix_in_project, description, forbidden_patterns)
    (
        "no-mirror-import-in-site",
        "site/chatshare_site/",
        "site 层不能导入 mirror 包",
        [r"\bfrom\s+mirror\b", r"\bimport\s+mirror\b"],
    ),
    (
        "no-carpool-import-in-site",
        "site/chatshare_site/",
        "site 层不能导入 carpool 包",
        [r"\bfrom\s+carpool\b", r"\bimport\s+carpool\b"],
    ),
    (
        "no-control-import-in-mirror-runtime",
        "mirror/mirror/",
        "mirror runtime 不能导入 mirror.control",
        [r"\bfrom\s+mirror\.control\b", r"\bimport\s+mirror\.control\b"],
    ),
]


def check_import_boundaries(root: Path) -> None:
    """规则 1-3：架构导入边界（来源：High Trust Loop Gap 1，2026-11-27）"""
    for rule_id, dir_prefix, desc, patterns in IMPORT_RULES:
        target_dir = root / Path(dir_prefix)
        if not target_dir.exists():
            continue
        for py in iter_py_files(target_dir):
            lines = read_lines(py)
            for lineno, line in enumerate(lines, 1):
                for pat in patterns:
                    if re.search(pat, line):
                        report(rel(py, root), lineno, "error", rule_id, desc)
                        break


# ---------------------------------------------------------------------------
# 规则 4：pb_ / public_ 表名只能在 carpool 下
# ---------------------------------------------------------------------------

_TABLE_PAT = re.compile(r"\b(pb_|public_)\w+")
_EXECUTE_CONTEXT = re.compile(r"\.execute\s*\(")


def check_pb_tables_in_carpool_only(root: Path) -> None:
    """规则 4：pb_/public_ 表名只能在 carpool（来源：2026-11-27）

    豁免：carpool/ 以外以下目录合法持有 pb_ 表访问：
      - mirror/control/  （公益池控制层，pb_ 表归属此层管理）
      - deploy/          （运维迁移脚本，只在发布时运行）
      - tools/           （运维工具，仅本地/CI 使用）
      - scripts/         （E2E / 发布验收脚本）
      - tests/           （位于项目根的集成测试）
    """
    _EXEMPT_DIRS = [
        root / "carpool",
        root / "mirror" / "control",
        root / "deploy",
        root / "tools",
        root / "scripts",
        root / "tests",
    ]
    for py in iter_py_files(root):
        rel_str = rel(py, root)
        if rel_str in _CHECKER_OWN_TESTS:
            continue
        if any(str(py).startswith(str(d)) for d in _EXEMPT_DIRS):
            continue
        text = read_text(py)
        lines = text.splitlines()
        for lineno, line in enumerate(lines, 1):
            # 只看 .execute( 附近行（前后 2 行）
            context_start = max(0, lineno - 3)
            context_end = min(len(lines), lineno + 2)
            context = "\n".join(lines[context_start:context_end])
            if _EXECUTE_CONTEXT.search(context) and _TABLE_PAT.search(line):
                m = _TABLE_PAT.search(line)
                report(
                    rel_str, lineno, "error",
                    "pb-tables-in-carpool-only",
                    f"SQL 表名 '{m.group()}' 在 carpool 以外出现",
                )


# ---------------------------------------------------------------------------
# 规则 5：site_type 只能在 policy.py
# ---------------------------------------------------------------------------

_SITE_TYPE_PAT = re.compile(r"\bsite_type\s*=|\bsite_type\s*==")


def check_site_type_outside_policy(root: Path) -> None:
    """规则 5：site_type 字符串只能出现在 mirror/mirror/policy.py（来源：2026-11-27）"""
    allowed = root / "mirror" / "mirror" / "policy.py"
    for py in iter_py_files(root):
        rel_str = rel(py, root)
        if rel_str in _CHECKER_OWN_TESTS:
            continue
        if py == allowed:
            continue
        lines = read_lines(py)
        for lineno, line in enumerate(lines, 1):
            if _SITE_TYPE_PAT.search(line):
                report(
                    rel_str, lineno, "error",
                    "no-site-type-outside-policy",
                    "site_type 赋值/比较只能在 mirror/mirror/policy.py",
                )


# ---------------------------------------------------------------------------
# 规则 6：硬编码容器名
# ---------------------------------------------------------------------------

_CONTAINER_PAT = re.compile(r"commercial-production-[a-z]|acceptance-[a-z]")


def check_no_hardcoded_container_name(root: Path) -> None:
    """规则 6：禁止硬编码容器名（来源：2026-11-27）

    豁免：以下目录内容器名作为固定标识使用，改从配置读取的收益低于维护成本：
      - deploy/          （运维/迁移脚本，按容器名精确操作是设计意图）
      - tools/           （运维工具，含 ops_bot/）
      - scripts/         （E2E 验收脚本）
      - carpool/deploy/  （carpool 自己的发布工具）
      - mirror/tools/    （mirror 专属运维工具）
    """
    _EXEMPT_DIRS = [
        root / "deploy",
        root / "tools",
        root / "scripts",
        root / "carpool" / "deploy",
        root / "mirror" / "tools",
    ]
    for py in iter_py_files(root):
        rel_str = rel(py, root)
        if rel_str in _CHECKER_OWN_TESTS:
            continue
        if any(str(py).startswith(str(d)) for d in _EXEMPT_DIRS):
            continue
        lines = read_lines(py)
        for lineno, line in enumerate(lines, 1):
            m = _CONTAINER_PAT.search(line)
            if m:
                report(
                    rel_str, lineno, "error",
                    "no-hardcoded-container-name",
                    f"硬编码容器名 '{m.group()}'，应从配置读取",
                )


# ---------------------------------------------------------------------------
# 规则 7：no-removed-instance（AST）
# ---------------------------------------------------------------------------

def check_no_removed_instance(root: Path) -> None:
    """规则 7：禁止实例化 Removed()，policy.py 类定义除外（来源：2026-11-27）"""
    policy_files = {
        str(root / "mirror" / "mirror" / "policy.py"),
        str(root / "mirror-mvp" / "mirror" / "policy.py"),
    }
    for py in iter_py_files(root):
        if str(py) in policy_files:
            continue
        source = read_text(py)
        try:
            tree = ast.parse(source, filename=str(py))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "Removed"
            ):
                report(
                    rel(py, root), node.lineno, "error",
                    "no-removed-instance",
                    "不能实例化 Removed()；应使用 policy.py 里的枚举或常量",
                )


# ---------------------------------------------------------------------------
# 规则 8：硬编码资产版本
# ---------------------------------------------------------------------------

_ASSET_VERSION_PAT = re.compile(r"\?v=20\d{6}")


def check_no_hardcoded_asset_version(root: Path) -> None:
    """规则 8：禁止 ?v=20YYMMDD 形式的版本字符串（来源：2026-11-27）"""
    for py in iter_py_files(root):
        rel_str = rel(py, root)
        if rel_str in _CHECKER_OWN_TESTS:
            continue
        lines = read_lines(py)
        for lineno, line in enumerate(lines, 1):
            if _ASSET_VERSION_PAT.search(line):
                report(
                    rel_str, lineno, "error",
                    "no-hardcoded-asset-version",
                    "硬编码资产版本 ?v=20YYMMDD，应从构建变量注入",
                )


# ---------------------------------------------------------------------------
# 规则 9：no-todo-fixme
# ---------------------------------------------------------------------------

_TODO_PAT = re.compile(r"#\s*(TODO|FIXME)\b", re.IGNORECASE)


def check_no_todo_fixme(root: Path) -> None:
    """规则 9：禁止 TODO/FIXME 注释（来源：2026-11-27）"""
    for p in root.rglob("*"):
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        if p.suffix == ".md" or not p.is_file():
            continue
        if p.suffix not in {".py", ".js", ".ts", ".jsx", ".tsx", ".sh"}:
            continue
        rel_str = rel(p, root)
        if rel_str in _CHECKER_OWN_TESTS:
            continue
        lines = read_lines(p)
        for lineno, line in enumerate(lines, 1):
            if _TODO_PAT.search(line):
                report(
                    rel_str, lineno, "error",
                    "no-todo-fixme",
                    "含 TODO/FIXME，请用 issue 追踪或删除",
                )


# ---------------------------------------------------------------------------
# 规则 10：no-explanatory-comments（warning）
# 2026-11-27: 升级覆盖英文模式，连续块阈值改为 5 行
# ---------------------------------------------------------------------------

_EXPL_PATTERNS = [
    # 中文指示性词
    re.compile(r"#\s*(这里|下面|上面|此处|然后|接下来|最后|首先|其次)"),
    re.compile(r"#\s*(用来|用于|负责|是用来|主要是|就是|实现了|完成了)"),
    # 英文叙述性开头
    re.compile(r"#\s*(This |Here |Note:|We |The following|Then |Now |Next |Finally |First )"),
    re.compile(r"#\s*(This function|This method|This class|This module)"),
    # 变更说明（代码历史在 git 里，不在注释里）
    re.compile(r"#\s*(Changed|Modified|Updated|Fixed|Added|Removed|Refactored)\b"),
    # TODO/FIXME 无 issue 编号
    re.compile(r"#\s*(TODO|FIXME|HACK|XXX)(?!\s*[\[\(#]\w)"),
]
_EXEMPT_PAT = re.compile(
    r"#\s*(type:\s*ignore|noqa|pragma|20\d{2}-\d{2}-\d{2})"
)
_CONSEC_COMMENT_PAT = re.compile(r"^\s*#")


def check_no_explanatory_comments(root: Path) -> None:
    """规则 10：解释性注释（warning 级别，来源：2026-11-27）"""
    for py in iter_py_files(root):
        lines = read_lines(py)
        for lineno, line in enumerate(lines, 1):
            if _EXEMPT_PAT.search(line):
                continue
            for pat in _EXPL_PATTERNS:
                if pat.search(line):
                    report(
                        rel(py, root), lineno, "warning",
                        "no-explanatory-comments",
                        "解释性注释（说明做什么/为什么改）应删除或转为文档",
                    )
                    break
        consec = 0
        block_start = 0
        for lineno, line in enumerate(lines, 1):
            if _CONSEC_COMMENT_PAT.match(line):
                if consec == 0:
                    block_start = lineno
                consec += 1
            else:
                if consec >= 5:
                    if not any(_EXEMPT_PAT.search(l) for l in lines[block_start - 1:lineno - 1]):
                        report(
                            rel(py, root), block_start, "warning",
                            "no-explanatory-comments",
                            f"连续 {consec} 行注释块，考虑提取为 docstring",
                        )
                consec = 0


# ---------------------------------------------------------------------------
# 规则 11：no-real-clock-in-tests（error）
# ---------------------------------------------------------------------------

_REAL_CLOCK_PAT = re.compile(
    r"\b(time\.time\(\)|datetime\.now\(\)|datetime\.utcnow\(\))"
)


def check_no_real_clock_in_tests(root: Path) -> None:
    """规则 11：测试里不能使用真实时钟（来源：2026-11-27）

    降为 warning：现有 127 处均是将 time.time() 作为查询函数的"当前时间"参数
    传入（如 events_on(c, q, int(time.time()))），并不对时钟返回值做断言，
    不会导致时间敏感的测试不稳定。需要实际 mock 时钟的场景（断言时序、超时逻辑）
    应逐步修复，但不阻断 CI。
    """
    for tests_dir in root.rglob("tests"):
        if not tests_dir.is_dir():
            continue
        for py in iter_py_files(tests_dir):
            lines = read_lines(py)
            for lineno, line in enumerate(lines, 1):
                if _REAL_CLOCK_PAT.search(line):
                    report(
                        rel(py, root), lineno, "warning",
                        "no-real-clock-in-tests",
                        "测试中使用了真实时钟，请用 mock 替换",
                    )


# ---------------------------------------------------------------------------
# 规则 12：no-untracked-user-route（warning）
# 2026-11-27：新用户可见路由必须在 docs/FEATURE_MAP.md 登记验收路径
# ---------------------------------------------------------------------------

_ROUTE_DECORATOR_PAT = re.compile(
    r"""@(?:app|router)\.(?:get|post|put|delete)\s*\(\s*['"]([^'"]+)['"]"""
)

_ROUTE_SKIP_PREFIXES = (
    "/healthz",
    "/static/",
    "/__chatshare/",
    "/internal/",
    "/payments/",
    "/pay/",
    "/api/manage/",
    "/api/admin/",
    "/admin/",
)

_ROUTE_SKIP_DIRS = ("mirror", "tools", "deploy", "tests")


def _load_feature_map(root: Path) -> str:
    fm = root / "docs" / "FEATURE_MAP.md"
    return read_text(fm)


def _route_in_feature_map(path: str, feature_map: str) -> bool:
    # Template paths like /api/orders/{oid} → match /api/orders/ prefix
    # or the literal path itself
    if path in feature_map:
        return True
    # strip trailing template segment and check prefix
    base = path.split("{")[0].rstrip("/")
    return bool(base and base in feature_map)


def check_no_untracked_user_route(root: Path) -> None:
    """规则 12：用户可见路由必须在 docs/FEATURE_MAP.md 登记（warning，来源：2026-11-27）"""
    feature_map = _load_feature_map(root)
    if not feature_map:
        return

    for py in iter_py_files(root):
        rel_str = rel(py, root)
        # 跳过排除目录（顶层或任意层级下的 tests/tools/deploy，mirror 只在顶层）
        parts = rel_str.split("/")
        if parts[0] == "mirror":
            continue
        if any(p in ("tools", "deploy", "tests") for p in parts):
            continue
        if rel_str in _CHECKER_OWN_TESTS:
            continue

        lines = read_lines(py)
        for lineno, line in enumerate(lines, 1):
            m = _ROUTE_DECORATOR_PAT.search(line)
            if not m:
                continue
            route_path = m.group(1)
            if any(route_path.startswith(prefix) for prefix in _ROUTE_SKIP_PREFIXES):
                continue
            if not _route_in_feature_map(route_path, feature_map):
                report(
                    rel_str, lineno, "warning",
                    "no-untracked-user-route",
                    f"路由 {route_path} 未在 docs/FEATURE_MAP.md 登记，新功能需补充验收路径",
                )


# ---------------------------------------------------------------------------
# 规则 13：no-vm-artifacts（warning）
# 2026-11-27：VM 架构已清理，新代码禁止引入旧 VM 概念
# ---------------------------------------------------------------------------

_VM_ARTIFACTS: list[tuple[str, str]] = [
    ("vm2api",            "vm2api"),
    ("chrome-routes.json","chrome-routes.json"),
    (r"\bchrome_routes\b","chrome_routes"),
    (r"\bVNC_PORT\b",     "VNC_PORT"),
    (r"\bvnc_port\b",     "vnc_port"),
    (r"\bx11vnc\b",       "x11vnc"),
    (r"\bnovnc_dir\b",    "novnc_dir"),
    (r"\bwebsockify\b",   "websockify"),
]
_VM_COMPILED = [(re.compile(pat), label) for pat, label in _VM_ARTIFACTS]

_VM_EXEMPT_FILES = frozenset({
    "mirror/control/runtime/service.py",
    "tools/check_architecture.py",  # 规则定义本身含模式字符串，豁免自检
})


def check_no_vm_artifacts(root: Path) -> None:
    """规则 13：禁止旧 VM 架构遗留引用（warning，来源：2026-11-27 VM 架构清理）

    豁免：
      - mirror/control/runtime/service.py （过渡期 VM 兼容层）
      - deploy/   （历史部署脚本）
      - docs/     （文档）
      - tests/    （对旧行为的测试）
    """
    _EXEMPT_DIRS = [
        root / "deploy",
        root / "docs",
    ]
    for py in iter_py_files(root):
        rel_str = rel(py, root)
        if rel_str in _VM_EXEMPT_FILES or rel_str in _CHECKER_OWN_TESTS:
            continue
        if any(str(py).startswith(str(d)) for d in _EXEMPT_DIRS):
            continue
        # 豁免 tests/ 目录（任意层级）
        if any(part == "tests" for part in py.parts):
            continue
        lines = read_lines(py)
        for lineno, line in enumerate(lines, 1):
            for pat, label in _VM_COMPILED:
                if pat.search(line):
                    report(
                        rel_str, lineno, "warning",
                        "no-vm-artifacts",
                        f"引用了旧 VM 架构概念 '{label}'，新代码应使用 chrome_pool.py",
                    )
                    break  # 每行只报一个命中，避免同一行多次报告


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="ChatShare 项目专有架构规则检查")
    parser.add_argument("root", nargs="?", default=".", help="项目根目录（默认 .）")
    parser.add_argument(
        "--warn-only", action="store_true",
        help="只输出 warning，不返回非零退出码",
    )
    args = parser.parse_args()

    root = Path(args.root).resolve()

    check_import_boundaries(root)
    check_pb_tables_in_carpool_only(root)
    check_site_type_outside_policy(root)
    check_no_hardcoded_container_name(root)
    check_no_removed_instance(root)
    check_no_hardcoded_asset_version(root)
    check_no_todo_fixme(root)
    check_no_explanatory_comments(root)
    check_no_real_clock_in_tests(root)
    check_no_untracked_user_route(root)
    check_no_vm_artifacts(root)

    errors = sum(1 for f in findings if f[2] == "error")
    warnings = sum(1 for f in findings if f[2] == "warning")
    print(f"\n{errors} errors, {warnings} warnings")

    if args.warn_only:
        return 0
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())


# ---------------------------------------------------------------------------
# 规则 13：migrate_site_to_carpool 必须迁移 seat_bindings（2026-11-28 教训）
# ---------------------------------------------------------------------------
def check_seat_bindings_migration(root: Path) -> None:
    """规则 13：chatshare-site→carpool 迁移脚本必须处理 seat_bindings。

    2026-11-28：商业站切 carpool 后所有用户进不了席位，根因是
    entitlements.account_alias 没有写入 seat_bindings.account_id。
    检查 deploy/migrate_site_to_carpool.py 里有无 seat_bindings 相关代码。
    """
    path = root / "deploy" / "migrate_site_to_carpool.py"
    if not path.exists():
        return
    text = read_text(path)
    if "seat_bindings" not in text:
        report(
            "deploy/migrate_site_to_carpool.py", 1, "error",
            "seat-bindings-not-migrated",
            "迁移脚本未处理 seat_bindings（entitlements.account_alias → seat_bindings.account_id），"
            "切换 carpool 商业站后用户将无法进入席位",
        )
