"""Acceptance CLI: L1 protocol, L2 existing suites, L3 headless render.

    python -m tools.acceptance.run --layer l1
    python -m tools.acceptance.run --layer l2
    python -m tools.acceptance.run --layer l3
    python -m tools.acceptance.run --layer all

Run from `mirror/` with the repository venv, e.g.

    PYTHONPATH=.:.. /Users/Zhuanz/chat-mirror/.venv/bin/python \
        -m tools.acceptance.run --layer all

Exit status is non-zero when any check fails.  A layer whose documented
precondition is absent prints `SKIP <layer> ... reason=...` and does not turn
the run red: missing credentials are not evidence of a regression.  A layer is
never skipped silently, and a failure to acquire credentials while they are
present is a FAIL, not a SKIP.

L2 runs the exact commands in docs/DEVELOPMENT.md.  It never deselects tests,
never uses `--no-verify`, and reports the counts pytest actually printed.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# Allow both `python -m tools.acceptance.run` and direct execution.  The
# package lives under `mirror/tools`, and the repo's own modules are imported
# as `mirror.*`, so `mirror/` has to be on sys.path either way.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from . import CheckResult, LayerReport
from .session import (SkipSession, SessionError, acquire, credentials_present,
                      describe, missing_env)

MIRROR_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = MIRROR_ROOT.parent
DEFAULT_VENV = "/Users/Zhuanz/chat-mirror/.venv/bin/python"


def _print_result(result: CheckResult) -> None:
    print(result.line(), flush=True)


def _session():
    """Acquire once and reuse.  Returns (session | None, skip | None, error | None)."""
    if not credentials_present():
        return None, "missing_env: " + ", ".join(missing_env()), None
    try:
        seat = acquire()
    except SkipSession as error:
        return None, str(error), None
    except SessionError as error:
        return None, None, str(error)
    print("SESSION " + describe(seat), flush=True)
    return seat, None, None


def _layer_l1(seat) -> LayerReport:
    from . import checks_protocol
    started = time.monotonic()
    report = LayerReport("L1")
    try:
        report.results = checks_protocol.run(seat)
    except Exception as error:  # a broken check must not hide the others
        report.results.append(CheckResult(
            "L1", "internal", False,
            evidence=f"{type(error).__name__}: {error}"))
    report.duration = time.monotonic() - started
    return report


# The three invocations from docs/DEVELOPMENT.md.  Each runs in its own process
# because the three `tests` packages share a name and must not share imports.
_PYTEST_COUNTS = {
    "passed": re.compile(r"(\d+) passed"),
    "failed": re.compile(r"(\d+) failed"),
    "skipped": re.compile(r"(\d+) skipped"),
    "error": re.compile(r"(\d+) errors?"),
    "xfailed": re.compile(r"(\d+) xfailed"),
    "xpassed": re.compile(r"(\d+) xpassed"),
    "deselected": re.compile(r"(\d+) deselected"),
}


def _counts(text: str) -> dict[str, int]:
    found = {}
    for name, pattern in _PYTEST_COUNTS.items():
        match = pattern.search(text)
        if match:
            found[name] = int(match.group(1))
    return found


def _summary_line(text: str) -> str:
    for line in reversed(text.strip().splitlines()):
        if " passed" in line or " failed" in line or " error" in line:
            return " ".join(line.split())
    return ""


def _suite(name: str, cwd: Path, pythonpath: str, targets: list[str],
           venv: str, timeout: float) -> CheckResult:
    command = [venv, "-m", "pytest", "-q", *targets, "--tb=short"]
    environment = dict(os.environ)
    environment["PYTHON_DOTENV_DISABLED"] = "1"
    environment["PYTHONPATH"] = pythonpath
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command, cwd=str(cwd), env=environment, capture_output=True,
            text=True, timeout=timeout)
    except FileNotFoundError:
        return CheckResult(
            "L2", name, False,
            evidence=f"python not found: {venv}")
    except subprocess.TimeoutExpired as error:
        output = (error.stdout or b"")
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        return CheckResult(
            "L2", name, False,
            evidence=f"timeout={timeout:.0f}s cwd={cwd} tail={output[-300:]!r}")
    duration = time.monotonic() - started
    output = (completed.stdout or "") + (completed.stderr or "")
    summary = _summary_line(output)
    counts = _counts(summary) or _counts(output)
    failed = completed.returncode != 0 or counts.get("failed", 0) or counts.get("error", 0)
    if failed:
        tail = "\n".join(output.strip().splitlines()[-25:])
        print(f"--- {name} tail ---\n{tail}", flush=True)
    evidence = (f"cwd={cwd} exit={completed.returncode} "
                f"passed={counts.get('passed', 0)} failed={counts.get('failed', 0)} "
                f"skipped={counts.get('skipped', 0)} errors={counts.get('error', 0)} "
                f"duration={duration:.2f}s summary={summary!r}")
    return CheckResult("L2", name, not failed, evidence=evidence)


def _layer_l2() -> LayerReport:
    started = time.monotonic()
    report = LayerReport("L2")
    venv = os.environ.get("MIRROR_E2E_VENV", DEFAULT_VENV)
    if not Path(venv).exists():
        report.results.append(CheckResult(
            "L2", "venv", False,
            evidence=f"missing venv python: {venv}; set MIRROR_E2E_VENV"))
        report.duration = time.monotonic() - started
        return report
    timeout = float(os.environ.get("MIRROR_E2E_L2_SECONDS", "1200"))
    suites = (
        ("business", REPO_ROOT, "site:mirror:mirror/control",
         ["site/tests", "tests/commercial_acceptance"]),
        ("control", MIRROR_ROOT / "control", ".:..", []),
        ("mirror", MIRROR_ROOT, ".:..", []),
    )
    for name, cwd, pythonpath, targets in suites:
        result = _suite(name, cwd, pythonpath, targets, venv, timeout)
        report.results.append(result)
    report.duration = time.monotonic() - started
    return report


def _layer_l3(seat) -> LayerReport:
    from . import checks_render
    started = time.monotonic()
    report = LayerReport("L3")
    try:
        # The render checks drive an async Playwright session, so this layer is
        # awaitable while L1/L2 are plain calls. Running it through asyncio here
        # keeps the CLI synchronous for the caller.
        #
        # One retry: the SPA replaces frames while the checks read them, and a
        # detached frame is a property of the browser's timing, not of the
        # product. A second consecutive failure is reported as-is.
        try:
            report.results = asyncio.run(checks_render.run(seat))
        except Exception as first:
            if "detached" not in str(first).lower():
                raise
            report.results = asyncio.run(checks_render.run(seat))
    except Exception as error:
        report.results.append(CheckResult(
            "L3", "internal", False,
            evidence=f"{type(error).__name__}: {error}"))
    report.duration = time.monotonic() - started
    return report


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="ChatShare mirror acceptance: L1 protocol, L2 suites, L3 render")
    parser.add_argument("--layer", choices=("l1", "l2", "l3", "all"),
                        default="l1", help="which layer to run (default: l1)")
    parser.add_argument("--json", action="store_true",
                        help="also emit a machine-readable summary on stdout")
    args = parser.parse_args(argv)

    requested = ("l1", "l2", "l3") if args.layer == "all" else (args.layer,)
    seat = None
    session_skip = None
    session_error = None
    if "l1" in requested or "l3" in requested:
        seat, session_skip, session_error = _session()

    reports: list[LayerReport] = []
    for layer in requested:
        if layer in ("l1", "l3"):
            if session_skip:
                report = LayerReport(layer.upper(), skip_reason=session_skip)
                print(f"SKIP {layer.upper()} reason={session_skip}", flush=True)
                print(report.verdict_line(), flush=True)
                reports.append(report)
                continue
            if session_error:
                result = CheckResult(
                    layer.upper(), "session", False,
                    evidence=session_error)
                _print_result(result)
                report = LayerReport(layer.upper(), results=[result])
                print(report.verdict_line(), flush=True)
                reports.append(report)
                continue
        if layer == "l1":
            report = _layer_l1(seat)
        elif layer == "l2":
            report = _layer_l2()
        else:
            report = _layer_l3(seat)
        for result in report.results:
            _print_result(result)
        print(report.verdict_line(), flush=True)
        reports.append(report)

    failed = sum(report.failed for report in reports)
    skipped_layers = [report.layer.upper() for report in reports
                      if report.verdict == "SKIP"]
    if args.json:
        import json
        print("JSON " + json.dumps({
            "verdict": "FAIL" if failed else "PASS",
            "failed": failed,
            "layers": [report.as_dict() for report in reports],
        }, ensure_ascii=False), flush=True)
    if failed:
        print(f"RESULT FAIL failed_checks={failed}", flush=True)
        return 1
    if skipped_layers:
        print(f"RESULT PASS skipped_layers={','.join(skipped_layers)}", flush=True)
    else:
        print("RESULT PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
