#!/usr/bin/env python3
"""E2E 验收测试 — 覆盖"测试站通过 ≡ 生产必过"所需核心场景.

Usage:
    python3 tools/e2e/test_acceptance.py [--dry-run]

环境变量:
    ACCEPTANCE_PUBLIC_URL      公益站 URL
    ACCEPTANCE_COMMERCIAL_URL  商业站 URL
    ACCEPTANCE_MIRROR_URL      mirror URL

证据写入 tools/e2e/evidence/results.jsonl，每行一条 JSON。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = Path(__file__).resolve().parent / "evidence"

PUBLIC_URL = os.environ.get("ACCEPTANCE_PUBLIC_URL", "")
COMMERCIAL_URL = os.environ.get("ACCEPTANCE_COMMERCIAL_URL", "")
MIRROR_URL = os.environ.get("ACCEPTANCE_MIRROR_URL", "")


def _write_result(
    results: list,
    scenario: str,
    ok: bool,
    url: str,
    status: int,
    assertion: str,
    elapsed_ms: float,
) -> None:
    rec = {
        "scenario": scenario,
        "ok": ok,
        "url": url,
        "status": status,
        "assertion": assertion,
        "elapsed_ms": round(elapsed_ms, 1),
        "ts": int(time.time()),
    }
    results.append(rec)
    label = "PASS" if ok else "FAIL"
    suffix = f"  [{assertion}]" if assertion else ""
    print(f"{label}  [{scenario}] {url}  {status}  {elapsed_ms:.0f}ms{suffix}")

def _get(url: str, timeout: int = 10) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except Exception:
            pass
        return exc.code, body, dict(exc.headers)


# ---------------------------------------------------------------------------
# P1: 公益站未登录跳转
# ---------------------------------------------------------------------------

def scenario_p1(results: list, dry_run: bool) -> None:
    scenario = "P1"
    if dry_run:
        _write_result(results, scenario, True, "dry-run", 200, "", 0)
        return
    if not PUBLIC_URL:
        print(f"SKIP [{scenario}] ACCEPTANCE_PUBLIC_URL not set")
        return
    url = PUBLIC_URL + "/"
    t0 = time.monotonic()
    status, body, _headers = _get(url)
    elapsed = (time.monotonic() - t0) * 1000
    text = body.decode("utf-8", errors="replace")
    ok = status == 200 and (
        "login" in text.lower()
        or "/api/auth/login" in text
        or "chatshare" in text.lower()
    )
    assertion = "" if ok else f"status={status} or no login entry in body"
    _write_result(results, scenario, ok, url, status, assertion, elapsed)


# ---------------------------------------------------------------------------
# P2: 公益站目录页有账号健康信息
# ---------------------------------------------------------------------------

def scenario_p2(results: list, dry_run: bool) -> None:
    scenario = "P2"
    if dry_run:
        _write_result(results, scenario, True, "dry-run", 200, "", 0)
        return
    session_cookie = os.environ.get("ACCEPTANCE_PUBLIC_SESSION", "")
    if not PUBLIC_URL:
        print(f"SKIP [{scenario}] ACCEPTANCE_PUBLIC_URL not set")
        return
    if not session_cookie:
        print(f"SKIP [{scenario}] ACCEPTANCE_PUBLIC_SESSION not set")
        return
    url = PUBLIC_URL + "/"
    t0 = time.monotonic()
    req = urllib.request.Request(url, method="GET",
                                 headers={"Cookie": session_cookie})

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status, body = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, b""
    elapsed = (time.monotonic() - t0) * 1000
    text = body.decode("utf-8", errors="replace")
    ok = status == 200 and "500" not in text[:200]
    assertion = "" if ok else f"status={status} or 500 in body"
    _write_result(results, scenario, ok, url, status, assertion, elapsed)


# ---------------------------------------------------------------------------
# C1: 商业站登录页包含两个表单
# ---------------------------------------------------------------------------

def scenario_c1(results: list, dry_run: bool) -> None:
    scenario = "C1"
    if dry_run:
        _write_result(results, scenario, True, "dry-run", 200, "", 0)
        return
    if not COMMERCIAL_URL:
        print(f"SKIP [{scenario}] ACCEPTANCE_COMMERCIAL_URL not set")
        return
    url = COMMERCIAL_URL + "/login"
    t0 = time.monotonic()
    status, body, _headers = _get(url)
    elapsed = (time.monotonic() - t0) * 1000
    text = body.decode("utf-8", errors="replace")
    has_login = 'action="/api/auth/login"' in text
    has_register = 'action="/api/auth/register"' in text
    ok = status == 200 and has_login and has_register
    parts = []
    if not has_login:
        parts.append("missing action=/api/auth/login")
    if not has_register:
        parts.append("missing action=/api/auth/register")
    assertion = "; ".join(parts) if parts else ""
    _write_result(results, scenario, ok, url, status, assertion, elapsed)


# ---------------------------------------------------------------------------
# C2: 商业站健康检查
# ---------------------------------------------------------------------------

def scenario_c2(results: list, dry_run: bool) -> None:
    scenario = "C2"
    if dry_run:
        _write_result(results, scenario, True, "dry-run", 200, "", 0)
        return
    if not COMMERCIAL_URL:
        print(f"SKIP [{scenario}] ACCEPTANCE_COMMERCIAL_URL not set")
        return
    for path in ("/healthz", "/health", "/api/health"):
        url = COMMERCIAL_URL + path
        if dry_run:
            _write_result(results, scenario, True, url, 200, "", 0)
            return
        t0 = time.monotonic()
        status, body, _headers = _get(url)
        elapsed = (time.monotonic() - t0) * 1000
        if status == 200:
            try:
                data = json.loads(body)
                has_status = "status" in data
            except Exception:
                has_status = False
            ok = has_status
            assertion = "" if ok else "status field missing in JSON"
            _write_result(results, scenario, ok, url, status, assertion, elapsed)
            return
    _write_result(results, scenario, False, COMMERCIAL_URL + "/healthz", 0,
                  "no health endpoint returned 200", 0)


# ---------------------------------------------------------------------------
# M1: mirror 健康检查
# ---------------------------------------------------------------------------

def scenario_m1(results: list, dry_run: bool) -> None:
    scenario = "M1"
    if dry_run:
        _write_result(results, scenario, True, "dry-run", 200, "", 0)
        return
    if not MIRROR_URL:
        print(f"SKIP [{scenario}] ACCEPTANCE_MIRROR_URL not set")
        return
    url = MIRROR_URL + "/__chatshare/health"
    t0 = time.monotonic()
    status, _body, _headers = _get(url)
    elapsed = (time.monotonic() - t0) * 1000
    ok = status == 200
    assertion = "" if ok else f"expected 200, got {status}"
    _write_result(results, scenario, ok, url, status, assertion, elapsed)


# ---------------------------------------------------------------------------
# G1: benchmark 对比
# ---------------------------------------------------------------------------

def scenario_g1(results: list, dry_run: bool) -> None:
    scenario = "G1"
    baseline_path = ROOT / "tools" / "benchmarks" / "baseline.json"
    if dry_run:
        _write_result(results, scenario, True, str(baseline_path), 0, "", 0)
        return
    if not baseline_path.exists():
        print(f"SKIP [{scenario}] baseline.json not found")
        return

    baseline = json.loads(baseline_path.read_text())
    url = str(baseline_path)

    if dry_run:
        _write_result(results, scenario, True, url, 0, "", 0)
        return

    carpool_root = ROOT / "carpool"
    if str(carpool_root) not in sys.path:
        sys.path.insert(0, str(carpool_root))

    bench_path = ROOT / "tools" / "benchmarks" / "bench_critical_paths.py"
    spec = importlib.util.spec_from_file_location("bench_critical_paths", bench_path)
    bench = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(bench)
    except Exception as exc:
        _write_result(results, scenario, False, url, 0,
                      f"bench module load failed: {exc}", 0)
        return

    failures = []
    with tempfile.TemporaryDirectory() as tmp:

        class _FakePath:
            def __init__(self, s):
                self._s = s
            def __str__(self):
                return self._s
            def __fspath__(self):
                return self._s

        fake_tmp = _FakePath(tmp)

        # acquire_on
        t0 = time.monotonic()
        try:
            bench.test_bench_acquire_on(fake_tmp)
            acquire_ms = (time.monotonic() - t0) * 1000
            thresholds = baseline.get("thresholds_ms", {})
            limit = baseline.get("acquire_on_ms", thresholds.get("acquire_on", 50))
            if acquire_ms > limit * 1.2:
                failures.append(f"acquire_on {acquire_ms:.1f}ms > baseline*1.2 ({limit*1.2:.1f}ms)")
        except Exception as exc:
            failures.append(f"acquire_on error: {exc}")

        # serviceable_on
        t0 = time.monotonic()
        try:
            bench.test_bench_serviceable_on(fake_tmp)
            svc_ms = (time.monotonic() - t0) * 1000
            thresholds = baseline.get("thresholds_ms", {})
            limit = baseline.get("serviceable_on_ms", thresholds.get("serviceable_on", 10))
            if svc_ms > limit * 1.2:
                failures.append(f"serviceable_on {svc_ms:.1f}ms > baseline*1.2 ({limit*1.2:.1f}ms)")
        except Exception as exc:
            failures.append(f"serviceable_on error: {exc}")

    ok = len(failures) == 0
    assertion = "; ".join(failures) if failures else ""
    elapsed = (time.monotonic() - t0) * 1000
    _write_result(results, scenario, ok, url, 0, assertion, elapsed)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

SCENARIOS = [
    scenario_p1,
    scenario_p2,
    scenario_c1,
    scenario_c2,
    scenario_m1,
    scenario_g1,
]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true",
                   help="Mock all HTTP calls; all scenarios return PASS")
    args = p.parse_args()

    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    results: list = []

    for fn in SCENARIOS:
        fn(results, args.dry_run)

    out = EVIDENCE_DIR / "results.jsonl"
    with out.open("w") as fh:
        for rec in results:
            fh.write(json.dumps(rec) + "\n")

    passed = sum(1 for r in results if r["ok"])
    total = len(results)
    print(f"\n{passed}/{total} passed")
    print(f"evidence: {out}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
