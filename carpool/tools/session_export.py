"""把一份**浏览器导出的会话**变成导入器认的凭据数组。

    python3 tools/session_export.py <导出的文件> \\
        | ssh ovh 'sudo docker exec -i carpool python -m carpool.import_sessions'

## 这份导出长什么样

浏览器那一侧导出来的是一条条 JSON，每条一个号：

    {"WARNING_BANNER": "…DO NOT SHARE…",
     "accessToken": "eyJ…", "sessionToken": "eyJ…",
     "account": {"id": "<uuid>", "planType": "plus", …},
     "user": {"email": "…"}, "expires": "…"}

实际到手的往往是**聊天软件存下来的 RTF**（`\\par` 换行、`\\'xx` 转义、
头上还带着 `{Courier;}` 这种格式组），所以这里先把 RTF 拆成纯文本，再按
花括号配对把 JSON 抠出来。

## 为什么要有这一步（一次教训）

2026-10-15：从老库里搬过来的 24 个号，凭据是「cookie jar 快照」，页面渲染
不出乘客的账号（能发消息，走的是上游匿名档）。**差别不在 jar 也不在出口，
在于会话令牌是不是活的**：同一批号，换上一份刚导出来的会话令牌，页面立刻
带账号数据（实测三次都是登录态）。

所以「一个号能不能用」的唯一凭据是**会话令牌**，而这条路不需要浏览器自动化：
拿到 ST 就能换出访问令牌、就能用。这个脚本负责把那份导出喂给导入器。

**不打印任何凭据值**：只报号、档位、有没有令牌。
"""
from __future__ import annotations

import argparse
import json
import re
import sys


def rtf_text(data: bytes) -> str:
    """RTF → 纯文本。够用就行：`\\'xx` 按字节还原，`\\par` 当换行。"""
    out: list[bytes] = []
    index = 0
    while index < len(data):
        byte = data[index:index + 1]
        if byte == b"\\":
            escaped = re.match(rb"\\'([0-9a-fA-F]{2})", data[index:index + 4])
            if escaped:
                out.append(bytes([int(escaped.group(1), 16)]))
                index += 4
                continue
            word = re.match(rb"\\([a-zA-Z]+)(-?\d+)? ?", data[index:index + 32])
            if word:
                if word.group(1) == b"par":
                    out.append(b"\n")
                index += word.end()
                continue
            index += 1
            continue
        out.append(byte)
        index += 1
    return b"".join(out).decode("cp936", "replace")


def objects_in(text: str) -> list[dict]:
    """把文本里那些以 `{"WARNING_BANNER"` 开头的 JSON 对象抠出来。

    从**它**开头配对，而不是从文本开头：头上那几组 RTF(`{Courier;}`) 会让
    深度永远回不到 0，一个对象都取不到（第一版就是这么白跑一趟的）。
    """
    found: list[dict] = []
    start = text.find('{"WARNING_BANNER"')
    depth, begin, in_string, escape = 0, None, False, False
    for index in range(max(0, start), len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                begin = index
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and begin is not None:
                try:
                    found.append(json.loads(text[begin:index + 1]))
                except ValueError:
                    pass
                begin = None
    return found


def as_record(entry: dict, user_agent: str, originator: str = "chatgpt.com") -> dict:
    """一条导出 → 导入器认的那份记录。"""
    account = entry.get("account") or {}
    return {
        "account_id": str(account.get("id") or ""),
        "tier": str(account.get("planType") or "plus").lower(),
        "session_token_v2": str(entry.get("sessionToken") or ""),
        "access_token": str(entry.get("accessToken") or ""),
        # 导出里没有 cookie 罐：这个号的会话完全由会话令牌承载（实测可用）。
        "jar": {},
        "user_agent": user_agent,
        "originator": originator,
        "email": str((entry.get("user") or {}).get("email") or ""),
        "expires": str(entry.get("expires") or ""),
    }


def read(path: str, user_agent: str) -> list[dict]:
    """读一份导出（RTF 或纯 JSON），去重（同一个号取会话令牌最长的那条）。"""
    data = open(path, "rb").read()
    text = rtf_text(data)
    entries = objects_in(text)
    if not entries:
        # 也可能是纯 JSON 数组
        try:
            loaded = json.loads(text)
            entries = loaded if isinstance(loaded, list) else [loaded]
        except ValueError:
            entries = []
    best: dict[str, dict] = {}
    for entry in entries:
        record = as_record(entry, user_agent)
        if not record["account_id"]:
            continue
        previous = best.get(record["account_id"])
        if previous is None or len(record["session_token_v2"]) > len(previous["session_token_v2"]):
            best[record["account_id"]] = record
    return list(best.values())


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="浏览器导出的会话 → 导入器认的数组")
    parser.add_argument("path")
    parser.add_argument("--user-agent", default="",
                        help="写进凭据的 UA；留空用一个 Chrome 的（实测能过）")
    args = parser.parse_args(argv)

    agent = args.user_agent or (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
    records = read(args.path, agent)
    if not records:
        print("这份文件里没有认出任何一条会话导出", file=sys.stderr)
        return 2

    json.dump(records, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    # 报账走 stderr：stdout 是给管道用的那一份纯净数据
    for record in sorted(records, key=lambda r: (r["tier"], r["account_id"])):
        print(f"  {record['account_id'][:8]}…  {record['tier']:<5} "
              f"会话令牌 {'有' if record['session_token_v2'] else '没有'}  "
              f"访问令牌 {'有' if record['access_token'] else '没有'}"
              f"{'  邮箱 ' + record['email'].split('@')[0][:3] + '…' if record['email'] else ''}",
              file=sys.stderr)
    print(f"读出 {len(records)} 个号（已按号去重）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
