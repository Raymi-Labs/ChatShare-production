"""Retired legacy importer. Use the console verification and CAS commit service."""
from __future__ import annotations

import argparse
import sys



class CredentialRejected(ValueError):
    """这份凭据不能进池子。消息是给操作的人看的，不含任何凭据值。

    是 `ValueError` 而不是 `SystemExit`：`put_record` 同时被命令行和后台页面
    调用，一个库函数用 `SystemExit` 会让 Web 请求直接结束 worker。
    命令行那个入口负责把它翻译成退出码。
    """


class LegacyImportRetired(CredentialRejected):
    """This entrypoint itself is retired, not the material it was handed.

    Callers must tell the operator to use `/console/imports`, never report the
    failure as a bad field of the old form.
    """


def put_record(conn, record: dict, *, tier: str, purpose: str, egress: str = "",
               fingerprint: str = "") -> int:
    """Retired direct-write adapter. All callers must use the verified wizard.

    Keeping a rejecting adapter gives old scripts and the legacy admin form a
    clear error while preventing a second account/credential write authority.
    No input material is persisted by this compatibility entrypoint.
    """
    if not str(record.get("user_agent") or "").strip():
        raise LegacyImportRetired(
            "旧导入入口已停用：请在 /console/imports 完成验证与确认提交。"
            "没有 user_agent 的凭据同样不会被接受。")
    raise LegacyImportRetired(
        "旧导入入口已停用：请在 /console/imports 完成验证与确认提交。"
        "运营暂停不会自动解除。")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="旧导入入口已停用；使用控制台验证向导")
    parser.add_argument("--tier", default="plus", choices=("free", "plus", "pro"))
    parser.add_argument("--purpose", default="paid", choices=("paid", "free", "off"))
    parser.add_argument("--egress", default="", help="已停用；出口由验证向导选择")
    # 指纹通常**跟着凭据一起来**（导出器从号池记录里读的那个 `impersonate`），
    # 所以命令行这个只是没有记录可用时的覆盖。给一个号换指纹本身是风险动作，
    # 默认应当是「原样搬」。
    parser.add_argument("--fingerprint", default="",
                        help="覆盖记录里的指纹；留空就用记录里的")
    parser.add_argument("--path", default="-", help="凭据 JSON 的路径，默认读 stdin")
    args = parser.parse_args(argv)

    print("旧导入入口已停用：请在 /console/imports 验证后 CAS 提交；本命令不读取或写入凭据。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
