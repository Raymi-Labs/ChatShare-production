#!/usr/bin/env python3
"""배포 전 환경 일관성 검사.

이 스크립트가 뽑아낸 실패 사례:
  2026-11-28: public benefit 컨테이너가 carpool.serve(상업용 앱)를 실행하고 있었음.
              compose.yml을 우회한 docker run 으로 재생성해서 발생.
  2026-11-28: public-environment.json의 origin이 컨테이너 CARPOOL_ORIGIN과 불일치,
              앱이 DB 접근을 거부.

사용법:
  python3 deploy/pre_deploy_check.py --site commercial-production
  python3 deploy/pre_deploy_check.py --site public-benefit
  python3 deploy/pre_deploy_check.py --all

종료 코드: 0 = 모두 통과, 1 = 하나 이상 실패.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parents[1]

# (컨테이너 이름, 예상 CMD 시작 문자열, 선택적 env key, state 마운트 경로)
SITE_SPECS: dict[str, dict] = {
    "commercial-production": {
        "containers": {
            "commercial-production-site": {
                "cmd_contains": "carpool.serve",
                "state_path": "/opt/chatshare-commercial-production/state",
                "env_identity": "CARPOOL_ENVIRONMENT_ID",
            },
            "commercial-production-mirror": {
                "cmd_contains": None,
                "state_path": "/opt/chatshare-commercial-production/state",
                "env_identity": None,
            },
            "commercial-production-control": {
                "cmd_contains": None,
                "state_path": "/opt/chatshare-commercial-production/state",
                "env_identity": None,
            },
        },
        "public_env_json": None,
    },
    "public-benefit": {
        "containers": {
            "chatshare-public-benefit-site-1": {
                "cmd_contains": "carpool.public_web",
                "state_path": "/home/ubuntu/chatshare-public-benefit/runtime/site-state",
                "env_identity": "CARPOOL_ENVIRONMENT_ID",
            },
            "chatshare-public-benefit-mirror-1": {
                "cmd_contains": None,
                "state_path": "/home/ubuntu/chatshare-public-benefit/runtime/mirror-state",
                "env_identity": None,
            },
        },
        "public_env_json": "/home/ubuntu/chatshare-public-benefit/runtime/site-state/public-environment.json",
    },
}


class Finding(NamedTuple):
    container: str
    check: str
    detail: str
    ok: bool


def docker(args: list[str]) -> str:
    result = subprocess.run(["docker"] + args, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"docker {args[0]} failed")
    return result.stdout.strip()


def inspect_container(name: str) -> dict | None:
    try:
        raw = docker(["inspect", name])
    except RuntimeError:
        return None
    data = json.loads(raw)
    return data[0] if data else None


def get_cmd(info: dict) -> str:
    cmd = info.get("Config", {}).get("Cmd") or []
    return " ".join(cmd)


def get_env(info: dict) -> dict[str, str]:
    env_list = info.get("Config", {}).get("Env") or []
    result = {}
    for item in env_list:
        if "=" in item:
            k, _, v = item.partition("=")
            result[k] = v
    return result


def get_mounts(info: dict) -> list[dict]:
    return info.get("Mounts") or []


def has_compose_label(info: dict) -> bool:
    labels = info.get("Config", {}).get("Labels") or {}
    return "com.docker.compose.project" in labels or "com.docker.compose.service" in labels


def check_container(name: str, spec: dict, ssh_host: str | None) -> list[Finding]:
    findings = []

    # 로컬 또는 원격 inspect
    if ssh_host:
        try:
            raw = subprocess.check_output(
                ["ssh", "-o", "ConnectTimeout=10", ssh_host,
                 f"sudo docker inspect {name}"],
                stderr=subprocess.DEVNULL, text=True,
            )
            data = json.loads(raw)
            info = data[0] if data else None
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            info = None
    else:
        info = inspect_container(name)

    if info is None:
        findings.append(Finding(name, "exists", "컨테이너를 찾을 수 없음", False))
        return findings

    # 1. compose 레이블 확인 — compose.yml 우회 감지
    via_compose = has_compose_label(info)
    findings.append(Finding(
        name, "compose_managed",
        "compose 레이블 있음" if via_compose else "레이블 없음: docker run으로 직접 생성된 것 같음",
        via_compose,
    ))

    # 2. CMD에 올바른 앱 엔트리포인트가 들어있는지
    expected_cmd = spec.get("cmd_contains")
    if expected_cmd:
        actual_cmd = get_cmd(info)
        ok = expected_cmd in actual_cmd
        findings.append(Finding(
            name, "cmd_identity",
            f"cmd={actual_cmd!r}, 예상 포함: {expected_cmd!r}",
            ok,
        ))

    # 3. /state bind mount 존재 여부
    state_path = spec.get("state_path")
    if state_path:
        mounts = get_mounts(info)
        bind_sources = [m["Source"] for m in mounts if m.get("Type") == "bind"]
        has_state = any(state_path in s or s.startswith(state_path) for s in bind_sources)
        findings.append(Finding(
            name, "state_mount",
            f"마운트={bind_sources}" if not has_state else f"확인됨 ({state_path})",
            has_state,
        ))

    # 4. CARPOOL_ENVIRONMENT_ID가 비어있지 않은지
    env_key = spec.get("env_identity")
    if env_key:
        env = get_env(info)
        val = env.get(env_key, "")
        ok = bool(val)
        findings.append(Finding(
            name, "env_identity",
            f"{env_key}={'(설정됨)' if ok else '(비어 있음 또는 없음)'}",
            ok,
        ))

    return findings


def check_public_env_json(json_path: str, site_container: str, ssh_host: str | None) -> list[Finding]:
    """public-environment.json의 origin이 실행 중인 컨테이너의 CARPOOL_ORIGIN과 일치하는지 확인."""
    findings = []

    if ssh_host:
        try:
            raw_json = subprocess.check_output(
                ["ssh", "-o", "ConnectTimeout=10", ssh_host,
                 f"cat {json_path}"],
                stderr=subprocess.DEVNULL, text=True,
            )
            try:
                raw_inspect = subprocess.check_output(
                    ["ssh", "-o", "ConnectTimeout=10", ssh_host,
                     f"sudo docker inspect {site_container}"],
                    stderr=subprocess.DEVNULL, text=True,
                )
                data = json.loads(raw_inspect)
                container_info = data[0] if data else None
            except (subprocess.CalledProcessError, json.JSONDecodeError):
                container_info = None
        except subprocess.CalledProcessError:
            findings.append(Finding("public-environment.json", "readable", f"{json_path} 읽기 실패", False))
            return findings
    else:
        p = Path(json_path)
        if not p.exists():
            findings.append(Finding("public-environment.json", "readable", f"{json_path} 없음", False))
            return findings
        raw_json = p.read_text()
        container_info = inspect_container(site_container)

    try:
        env_data = json.loads(raw_json)
    except json.JSONDecodeError as e:
        findings.append(Finding("public-environment.json", "valid_json", str(e), False))
        return findings

    json_origin = env_data.get("origin") or env_data.get("CARPOOL_ORIGIN") or ""

    if container_info:
        env = get_env(container_info)
        container_origin = env.get("CARPOOL_ORIGIN", "")
        ok = json_origin == container_origin
        findings.append(Finding(
            "public-environment.json", "origin_sync",
            f"json={json_origin!r} vs container={container_origin!r}",
            ok,
        ))
    else:
        findings.append(Finding(
            "public-environment.json", "origin_sync",
            f"컨테이너 {site_container}를 inspect할 수 없어 비교 불가",
            False,
        ))

    return findings


def run_site(site_name: str, ssh_host: str | None) -> list[Finding]:
    spec = SITE_SPECS.get(site_name)
    if spec is None:
        return [Finding(site_name, "config", f"알 수 없는 사이트: {site_name}", False)]

    all_findings: list[Finding] = []
    site_container = None

    for cname, cspec in spec["containers"].items():
        findings = check_container(cname, cspec, ssh_host)
        all_findings.extend(findings)
        if cspec.get("env_identity") and site_container is None:
            site_container = cname

    if spec["public_env_json"] and site_container:
        all_findings.extend(
            check_public_env_json(spec["public_env_json"], site_container, ssh_host)
        )

    return all_findings


def print_findings(site: str, findings: list[Finding]) -> bool:
    failures = [f for f in findings if not f.ok]
    print(f"\n{'='*60}")
    print(f"사이트: {site}  ({len(findings)}개 체크, {len(failures)}개 실패)")
    print(f"{'='*60}")
    for f in findings:
        mark = "OK" if f.ok else "FAIL"
        print(f"  [{mark}] {f.container} / {f.check}: {f.detail}")
    return len(failures) == 0


def main() -> int:
    parser = argparse.ArgumentParser(description="배포 전 환경 일관성 검사")
    parser.add_argument("--site", choices=list(SITE_SPECS), help="특정 사이트만 검사")
    parser.add_argument("--all", action="store_true", help="모든 사이트 검사")
    parser.add_argument("--ssh", metavar="HOST", help="원격 호스트 (e.g. ubuntu@15.204.47.100)")
    args = parser.parse_args()

    if not args.site and not args.all:
        parser.error("--site 또는 --all 중 하나를 지정하세요")

    sites = list(SITE_SPECS) if args.all else [args.site]
    all_ok = True

    for site in sites:
        findings = run_site(site, args.ssh)
        ok = print_findings(site, findings)
        all_ok = all_ok and ok

    print()
    if all_ok:
        print("모두 통과.")
    else:
        print("실패 항목 있음 — 위 FAIL 항목을 수정 후 재실행하세요.")

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
