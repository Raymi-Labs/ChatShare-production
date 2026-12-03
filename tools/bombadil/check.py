#!/usr/bin/env python3
"""Bombadil 基本属性检查器。

读取 /tmp/cs-stack-state.json 中的端口配置，对本地全栈执行三项检查：
  1. 无 5xx：所有端点返回非 5xx 状态码
  2. healthz 端点返回 200
  3. 商业站主页含实质内容（不含永久 loading 标记）

用法：
    python3 tools/bombadil/check.py [--state FILE]

退出码：
    0  全部 PASS
    1  至少一项 FAIL
"""
import argparse
import json
import sys
from pathlib import Path

try:
    import httpx
except ImportError:
    print("ERROR: httpx not installed — pip install httpx", file=sys.stderr)
    sys.exit(2)

DEFAULT_STATE = Path("/tmp/cs-stack-state.json")

LOADING_MARKERS = [
    "loading...",
    'class="loading"',
    "id=\"loading\"",
    "aria-label=\"loading\"",
    "<noscript>You need to enable JavaScript",
]


def _no_5xx(status: int) -> bool:
    return status < 500


def _is_200(status: int) -> bool:
    return status == 200


def run_checks(state: dict) -> list[dict]:
    mirror = state["mirror"]
    commercial = state["commercial"]
    public = state["public"]

    checks = [
        {
            "id": "C10",
            "name": "商业站 /healthz",
            "url": commercial + "/healthz",
            "method": "GET",
            "assertions": ["no_5xx", "is_200"],
        },
        {
            "id": "C1",
            "name": "商业站首页内容",
            "url": commercial + "/",
            "method": "GET",
            "assertions": ["no_5xx", "is_200", "no_loading"],
        },
        {
            "id": "C5",
            "name": "商业站 /api/products",
            "url": commercial + "/api/products",
            "method": "GET",
            "assertions": ["no_5xx"],
        },
        {
            "id": "P6",
            "name": "公益站 /healthz",
            "url": public + "/healthz",
            "method": "GET",
            "assertions": ["no_5xx", "is_200"],
        },
        {
            "id": "P3",
            "name": "公益站 /capacity",
            "url": public + "/capacity",
            "method": "GET",
            "assertions": ["no_5xx"],
        },
        {
            "id": "P1",
            "name": "公益站首页",
            "url": public + "/",
            "method": "GET",
            "assertions": ["no_5xx", "is_200"],
        },
        {
            "id": "M3",
            "name": "Mirror /healthz（/__chatshare/health）",
            "url": mirror + "/__chatshare/health",
            "method": "GET",
            "assertions": ["no_5xx", "is_200"],
        },
        {
            "id": "M2",
            "name": "Mirror /backend-api/models 非 5xx",
            "url": mirror + "/backend-api/models",
            "method": "GET",
            "assertions": ["no_5xx"],
        },
        {
            "id": "M1",
            "name": "Mirror tab-binding 心跳",
            "url": mirror + "/__chatshare/tab-binding",
            "method": "GET",
            "assertions": ["no_5xx"],
        },
    ]

    results = []
    with httpx.Client(timeout=10.0, follow_redirects=True) as client:
        for chk in checks:
            status = 0
            body = ""
            error = ""
            try:
                resp = client.request(chk["method"], chk["url"])
                status = resp.status_code
                body = resp.text
            except Exception as exc:
                error = str(exc)

            failures = []
            if error:
                failures.append(f"connection error: {error}")
            else:
                if "no_5xx" in chk["assertions"] and not _no_5xx(status):
                    failures.append(f"got {status} (5xx not allowed)")
                if "is_200" in chk["assertions"] and not _is_200(status):
                    failures.append(f"expected 200, got {status}")
                if "no_loading" in chk["assertions"]:
                    found = [m for m in LOADING_MARKERS if m.lower() in body.lower()]
                    if found:
                        failures.append(f"loading marker present: {found[0]!r}")

            ok = len(failures) == 0
            results.append({
                "id": chk["id"],
                "name": chk["name"],
                "status": status,
                "ok": ok,
                "detail": "; ".join(failures),
            })

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state", default=str(DEFAULT_STATE),
                        help=f"stack state file (default: {DEFAULT_STATE})")
    args = parser.parse_args()

    state_path = Path(args.state)
    if not state_path.exists():
        print(f"ERROR: state file not found: {state_path}", file=sys.stderr)
        print("       Start the stack with: python3 tools/cs/cs.py up", file=sys.stderr)
        sys.exit(1)

    try:
        state = json.loads(state_path.read_text())
    except json.JSONDecodeError as exc:
        print(f"ERROR: cannot parse state file: {exc}", file=sys.stderr)
        sys.exit(1)

    results = run_checks(state)

    passed = 0
    failed = 0
    for r in results:
        label = "PASS" if r["ok"] else "FAIL"
        detail = f"  [{r['detail']}]" if r["detail"] else ""
        print(f"{label}  [{r['id']}] {r['name']:45s}  HTTP {r['status']}{detail}")
        if r["ok"]:
            passed += 1
        else:
            failed += 1

    print(f"\n{passed}/{len(results)} PASS", end="")
    if failed:
        print(f"  {failed} FAIL")
        sys.exit(1)
    else:
        print()
        sys.exit(0)


if __name__ == "__main__":
    main()
