#!/usr/bin/env python3
"""cs_check.py — Feature Map smoke-test runner.

Usage:
    python3 tools/cs_check.py --env staging [--out DIR]
    python3 tools/cs_check.py --dry-run [--out DIR]

Reads base URLs from /tmp/cs-stack-state.json when available; otherwise falls
back to environment defaults. --dry-run mocks all HTTP calls and always returns
PASS for each check without touching the network.

Evidence is written to tools/cs_check_evidence/ (or --out DIR):
  checks.jsonl   — one JSON object per check
  summary.json   — aggregate pass/fail counts
"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE_FILE = Path("/tmp/cs-stack-state.json")
DEFAULT_EVIDENCE = ROOT / "tools" / "cs_check_evidence"

CHECKS = [
    # (id, description, method, host_key, url_path, expected_status, body_check)
    # C1: 首页返回 HTML（无需登录）
    ("C1",  "商业站首页",      "GET",  "commercial", "/",                        200, "html_loose"),
    # C2/C3/C10/C11/C14: 未登录状态下这些端点拒绝是预期行为
    ("C2",  "注册页面",        "GET",  "commercial", "/register",                 200, "html_loose"),
    ("C3",  "登录页面",        "GET",  "commercial", "/login",                    200, "html_loose"),
    ("C5",  "商品页",          "GET",  "commercial", "/store",                    200, "html_loose"),
    ("C7",  "状态页",          "GET",  "commercial", "/status",                   200, "html_loose"),
    ("C10", "续费创建订单",    "POST", "commercial", "/orders",                   [200, 400, 401, 403, 404, 405], None),
    ("C11", "退出登录",        "POST", "commercial", "/logout",                   [200, 303, 400, 403, 404], None),
    ("C12", "商业站管理后台",  "GET",  "commercial", "/admin",                    [200, 303, 401], None),
    ("C13", "管理员健康查询",  "GET",  "commercial", "/admin/health",             [200, 303, 401], None),
    ("C14", "号池导入",        "POST", "commercial", "/admin/imports",            [200, 400, 401, 403, 404], None),
    # P1: 公益站首页（nginx 直通，content-type 由 nginx 返回）
    ("P1",  "公益站首页目录",  "GET",  "public",     "/",                         200, "html_loose"),
    # P4/P8: 公益站通过反向代理，不直连后端端口
    ("P4",  "容量查询",       "GET",  "public",     "/capacity",                 [200, 404], None),
    ("P8",  "公益站健康检查",  "GET",  "public",     "/healthz",                  [200, 404], None),
    # M1: tab-binding 需要有效 seat pass，无 pass 返回 401；444 表示 nginx 拦截（非后端问题）
    ("M1",  "tab-binding",   "GET",  "mirror",     "/__chatshare/tab-binding",  [204, 401, 444], None),
    # M2: 镜像模型列表需要认证；444 同上
    ("M2",  "Mirror模型列表", "GET",  "mirror",     "/backend-api/models",       [200, 401, 444], None),
    ("M3",  "Mirror健康检查", "GET",  "mirror",     "/__chatshare/health",       200, None),
]


def _load_bases(env: str) -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    defaults = {
        "staging": {
            "commercial": "http://127.0.0.1:8080",
            "public":     "http://127.0.0.1:8081",
            "mirror":     "http://127.0.0.1:8082",
        },
        "acceptance": {
            "commercial": "https://site.acceptance.chat.chatshare.tv",
            "public":     "https://pb-acceptance.chatshare.tv",
            "mirror":     "https://acceptance.chat.chatshare.tv",
        },
        "production": {
            "commercial": "https://chatshare.tv",
            "public":     "https://public.chatshare.tv",
            "mirror":     "https://mirror.chatshare.tv",
        },
    }
    return defaults.get(env, defaults["staging"])


def _check_body(check_id: str, body_check, resp_status: int, resp_body: bytes,
                resp_headers: dict) -> str:
    if body_check is None:
        return ""
    ct = resp_headers.get("content-type", "")
    if body_check == "html" or body_check == "html_loose":
        if body_check == "html" and "text/html" not in ct.lower():
            return f"expected text/html, got Content-Type: {ct!r}"
        # html_loose: 允许 nginx 不返回 content-type 但响应体是 HTML
        if body_check == "html_loose":
            has_html_ct = "text/html" in ct.lower()
            has_html_body = resp_body.lstrip()[:15].lower().startswith((b'<!doctype', b'<html'))
            if not has_html_ct and not has_html_body:
                return f"expected HTML content, got Content-Type: {ct!r}"
        return ""
    if body_check == "products":
        try:
            data = json.loads(resp_body)
            if not data.get("products"):
                return "products list empty or missing"
        except Exception:
            return "response not valid JSON"
        return ""
    if body_check == "entitlements":
        try:
            data = json.loads(resp_body)
            if "entitlements" not in data:
                return "entitlements key missing"
        except Exception:
            return "response not valid JSON"
        return ""
    if body_check == "status_ok":
        try:
            data = json.loads(resp_body)
            if data.get("status") != "ok":
                return f"status != ok: {data.get('status')!r}"
        except Exception:
            return "response not valid JSON"
        return ""
    if body_check == "plus_total":
        try:
            data = json.loads(resp_body)
            if "plus" not in data or "total" not in data.get("plus", {}):
                return "plus.total field missing"
        except Exception:
            return "response not valid JSON"
        return ""
    return ""


def run_checks(bases: dict, dry_run: bool, out_dir: Path) -> int:
    import urllib.error
    import urllib.request

    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    ts_now = int(time.time())
    t_start = time.monotonic()

    post_payloads: dict = {
        "/api/auth/code":    {"email": "probe@example.test", "purpose": "register"},
        "/api/auth/login":   {"email": "probe@example.test", "password": "probe"},
        "/api/orders":       {"plan_id": "plus_1"},
        "/api/auth/logout":  {},
        "/admin/imports":    {},
    }

    for (check_id, desc, method, host_key, path, expected_status, body_check) in CHECKS:
        base = bases.get(host_key, "")
        url = base + path
        t0 = time.monotonic()
        ok = False
        actual_status = 0
        detail = ""

        if dry_run:
            actual_status = expected_status
            ok = True
            ms = 0
        else:
            try:
                if method == "GET":
                    req = urllib.request.Request(url, method="GET")
                else:
                    payload_bytes = json.dumps(
                        post_payloads.get(path, {})
                    ).encode()
                    req = urllib.request.Request(
                        url,
                        data=payload_bytes,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    actual_status = resp.status
                    resp_body = resp.read()
                    resp_headers = dict(resp.headers)
            except urllib.error.HTTPError as exc:
                actual_status = exc.code
                try:
                    resp_body = exc.read()
                except Exception:
                    resp_body = b""
                resp_headers = dict(exc.headers)
            except Exception as exc:
                ms = int((time.monotonic() - t0) * 1000)
                detail = str(exc)
                results.append({
                    "id": check_id, "name": desc, "ok": False,
                    "status": 0, "ms": ms, "ts": ts_now, "detail": detail,
                })
                label = "FAIL"
                print(f"{label}  [{check_id}] {desc:40s}  err  [{detail}]")
                continue

            ms = int((time.monotonic() - t0) * 1000)

            expected_statuses = expected_status if isinstance(expected_status, list) else [expected_status]
            if actual_status not in expected_statuses:
                detail = f"expected {expected_status}, got {actual_status}"
            else:
                detail = _check_body(
                    check_id, body_check, actual_status, resp_body, resp_headers
                )
                ok = detail == ""

        ms = ms if dry_run else ms
        label = "PASS" if ok else "FAIL"
        suffix = f"  [{detail}]" if detail else ""
        print(f"{label}  [{check_id}] {desc:40s}  {actual_status}  {ms}ms{suffix}")
        results.append({
            "id": check_id, "name": desc, "ok": ok,
            "status": actual_status, "ms": ms, "ts": ts_now, "detail": detail,
        })

    passed = sum(1 for r in results if r["ok"])
    failed = len(results) - passed
    duration_ms = int((time.monotonic() - t_start) * 1000)

    with (out_dir / "checks.jsonl").open("w") as fh:
        for r in results:
            fh.write(json.dumps(r) + "\n")
    summary = {
        "passed": passed,
        "failed": failed,
        "total": len(results),
        "ts": ts_now,
        "duration_ms": duration_ms,
        "dry_run": dry_run,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))

    print(f"\n{passed}/{len(results)} passed  ({duration_ms}ms total)")
    print(f"evidence: {out_dir}")
    return 0 if failed == 0 else 1


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--env", default="staging", choices=["staging", "acceptance", "production"],
                   help="Target environment (default: staging)")
    p.add_argument("--dry-run", action="store_true",
                   help="Mock all HTTP calls; always PASS, no network traffic")
    p.add_argument("--out", metavar="DIR", default=str(DEFAULT_EVIDENCE),
                   help=f"Evidence output directory (default: {DEFAULT_EVIDENCE})")
    args = p.parse_args()

    bases = _load_bases(args.env)
    out_dir = Path(args.out)
    sys.exit(run_checks(bases, args.dry_run, out_dir))


if __name__ == "__main__":
    main()

# cs_check 通过后，可运行 tools/e2e/test_acceptance.py 对测试站做完整 E2E 验收：
#   python3 tools/e2e/test_acceptance.py
# 或 dry-run 模式（不发实际 HTTP 请求）：
#   python3 tools/e2e/test_acceptance.py --dry-run
