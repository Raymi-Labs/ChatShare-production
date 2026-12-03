#!/usr/bin/env python3
"""
check_architecture.py 单元测试。
每条规则测 violation + clean 两个 case；no-explanatory-comments 额外测豁免条件。
"""

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

# 把 tools/ 加到 path 以便直接 import
sys.path.insert(0, str(Path(__file__).parent))

import check_architecture as ca


def run_checks_on_tree(tree: dict[str, str]) -> tuple[list, list]:
    """
    tree: {相对路径: 文件内容}
    返回 (errors, warnings)
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        for rel_path, content in tree.items():
            full = root / rel_path
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(textwrap.dedent(content), encoding="utf-8")

        # 重置全局 findings
        ca.findings.clear()
        ca.check_import_boundaries(root)
        ca.check_pb_tables_in_carpool_only(root)
        ca.check_site_type_outside_policy(root)
        ca.check_no_hardcoded_container_name(root)
        ca.check_no_removed_instance(root)
        ca.check_no_hardcoded_asset_version(root)
        ca.check_no_todo_fixme(root)
        ca.check_no_explanatory_comments(root)
        ca.check_no_real_clock_in_tests(root)

        errors = [f for f in ca.findings if f[2] == "error"]
        warnings = [f for f in ca.findings if f[2] == "warning"]
        return errors, warnings


def has_rule(findings, rule_id):
    return any(f[3] == rule_id for f in findings)


class TestNoMirrorImportInSite(unittest.TestCase):
    def test_violation(self):
        tree = {
            "site/chatshare_site/views.py": "from mirror.app import something\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertTrue(has_rule(errors, "no-mirror-import-in-site"))

    def test_clean(self):
        tree = {
            "site/chatshare_site/views.py": "from site_utils import helper\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-mirror-import-in-site"))


class TestNoCarpoolImportInSite(unittest.TestCase):
    def test_violation(self):
        tree = {
            "site/chatshare_site/catalog.py": "import carpool.db\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertTrue(has_rule(errors, "no-carpool-import-in-site"))

    def test_clean(self):
        tree = {
            "site/chatshare_site/catalog.py": "import json\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-carpool-import-in-site"))


class TestNoControlImportInMirrorRuntime(unittest.TestCase):
    def test_violation(self):
        tree = {
            "mirror/mirror/entry.py": "from mirror.control.admin import route\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertTrue(has_rule(errors, "no-control-import-in-mirror-runtime"))

    def test_clean(self):
        tree = {
            "mirror/mirror/entry.py": "from mirror.app import main\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-control-import-in-mirror-runtime"))


class TestPbTablesInCarpoolOnly(unittest.TestCase):
    def test_violation(self):
        tree = {
            "mirror/mirror/db.py": (
                "async def get():\n"
                "    await conn.execute('SELECT * FROM pb_accounts')\n"
            ),
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertTrue(has_rule(errors, "pb-tables-in-carpool-only"))

    def test_clean_in_carpool(self):
        tree = {
            "carpool/carpool/db.py": (
                "async def get():\n"
                "    await conn.execute('SELECT * FROM pb_accounts')\n"
            ),
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "pb-tables-in-carpool-only"))

    def test_clean_no_execute(self):
        tree = {
            "mirror/mirror/doc.py": "# pb_accounts is a table\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "pb-tables-in-carpool-only"))


class TestNoSiteTypeOutsidePolicy(unittest.TestCase):
    def test_violation(self):
        tree = {
            "mirror/mirror/app.py": "if site_type == 'commercial':\n    pass\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertTrue(has_rule(errors, "no-site-type-outside-policy"))

    def test_clean_in_policy(self):
        tree = {
            "mirror/mirror/policy.py": "if site_type == 'commercial':\n    pass\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-site-type-outside-policy"))


class TestNoHardcodedContainerName(unittest.TestCase):
    def test_violation(self):
        # 业务代码（非 deploy/tools/scripts）里硬编码容器名应报 error
        tree = {
            "mirror/mirror/something.py": (
                "IMAGE = 'commercial-production-mirror'\n"
            ),
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertTrue(has_rule(errors, "no-hardcoded-container-name"))

    def test_clean(self):
        tree = {
            "mirror/mirror/something.py": (
                "IMAGE = os.environ['CONTAINER_NAME']\n"
            ),
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-hardcoded-container-name"))

    def test_exempt_tools_dir(self):
        # tools/ 下的容器名是运维工具设计意图，不报 error
        tree = {
            "tools/ops_bot/something.py": (
                "IMAGE = 'commercial-production-mirror'\n"
            ),
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-hardcoded-container-name"))


class TestNoRemovedInstance(unittest.TestCase):
    def test_violation(self):
        tree = {
            "mirror/mirror/guard.py": (
                "from mirror.mirror.policy import Removed\n"
                "x = Removed()\n"
            ),
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertTrue(has_rule(errors, "no-removed-instance"))

    def test_clean_policy_definition(self):
        tree = {
            "mirror/mirror/policy.py": (
                "class Removed:\n"
                "    pass\n"
            ),
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-removed-instance"))

    def test_clean_no_instantiation(self):
        tree = {
            "mirror/mirror/guard.py": "# Removed items are logged\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-removed-instance"))


class TestNoHardcodedAssetVersion(unittest.TestCase):
    def test_violation(self):
        tree = {
            "site/chatshare_site/templates.py": (
                "url = '/static/app.js?v=20261127'\n"
            ),
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertTrue(has_rule(errors, "no-hardcoded-asset-version"))

    def test_clean(self):
        tree = {
            "site/chatshare_site/templates.py": (
                "url = f'/static/app.js?v={BUILD_HASH}'\n"
            ),
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-hardcoded-asset-version"))


class TestNoTodoFixme(unittest.TestCase):
    def test_violation(self):
        tree = {
            "mirror/mirror/app.py": "# TODO: remove this later\nx = 1\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertTrue(has_rule(errors, "no-todo-fixme"))

    def test_clean(self):
        tree = {
            "mirror/mirror/app.py": "x = 1  # intentional\n",
        }
        errors, _ = run_checks_on_tree(tree)
        self.assertFalse(has_rule(errors, "no-todo-fixme"))


class TestNoExplanatoryComments(unittest.TestCase):
    def test_violation_chinese(self):
        tree = {
            "mirror/mirror/app.py": "# 这里处理登录逻辑\nx = 1\n",
        }
        _, warnings = run_checks_on_tree(tree)
        self.assertTrue(has_rule(warnings, "no-explanatory-comments"))

    def test_violation_english(self):
        tree = {
            "mirror/mirror/app.py": "# Changed to fix the bug\nx = 1\n",
        }
        _, warnings = run_checks_on_tree(tree)
        self.assertTrue(has_rule(warnings, "no-explanatory-comments"))

    def test_violation_consecutive(self):
        tree = {
            "mirror/mirror/app.py": (
                "# line one\n"
                "# line two\n"
                "# line three\n"
                "x = 1\n"
            ),
        }
        _, warnings = run_checks_on_tree(tree)
        self.assertTrue(has_rule(warnings, "no-explanatory-comments"))

    def test_exempt_noqa(self):
        tree = {
            "mirror/mirror/app.py": "x = 1  # noqa: E501\n",
        }
        _, warnings = run_checks_on_tree(tree)
        self.assertFalse(has_rule(warnings, "no-explanatory-comments"))

    def test_exempt_date_comment(self):
        # 带日期的注释应该豁免
        tree = {
            "mirror/mirror/app.py": "# 2026-11-27 修复登录问题\nx = 1\n",
        }
        _, warnings = run_checks_on_tree(tree)
        self.assertFalse(has_rule(warnings, "no-explanatory-comments"))

    def test_clean_plain(self):
        tree = {
            "mirror/mirror/app.py": "x = 1\n",
        }
        _, warnings = run_checks_on_tree(tree)
        self.assertFalse(has_rule(warnings, "no-explanatory-comments"))


class TestNoRealClockInTests(unittest.TestCase):
    def test_violation_time_time(self):
        # 规则降为 warning：测试里的真实时钟用法报 warning
        tree = {
            "mirror/tests/test_something.py": (
                "import time\ndef test_x():\n    t = time.time()\n"
            ),
        }
        _, warnings = run_checks_on_tree(tree)
        self.assertTrue(has_rule(warnings, "no-real-clock-in-tests"))

    def test_violation_datetime_now(self):
        tree = {
            "mirror/tests/test_something.py": (
                "from datetime import datetime\n"
                "def test_x():\n    t = datetime.now()\n"
            ),
        }
        _, warnings = run_checks_on_tree(tree)
        self.assertTrue(has_rule(warnings, "no-real-clock-in-tests"))

    def test_clean_not_in_tests(self):
        tree = {
            "mirror/mirror/app.py": "import time\nt = time.time()\n",
        }
        _, warnings = run_checks_on_tree(tree)
        self.assertFalse(has_rule(warnings, "no-real-clock-in-tests"))


if __name__ == "__main__":
    unittest.main()
