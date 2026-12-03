#!/usr/bin/env python3
"""Host-only slot snapshots, read-only egress probes and Linux Chrome imports.

The console queues bounded jobs; only this process can read Chrome Pool loopback
metadata. Chrome exports are independently verified through the existing slot
relay before credentials change. Default is dry-run without reading secrets.
See README.md and deploy/linux-chrome/README.md for the private configuration.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mirror_control import (  # noqa: E402
    accounts,
    audit,
    chrome_imports,
    chrome_transport,
    chrome_worker,
    clock,
    export_validation,
    geo,
    identity,
    linux_chrome,
    slot_observability,
    slots,
)
from mirror_control.db import Db, one
from mirror_control.job_deadline import deadline  # noqa: E402

CONFIG_PATH = os.environ.get("SLOT_WORKER_CONFIG", "/opt/chatshare-slot-worker/config.json")
LOCK_PATH = "/run/chatshare-slot-worker.lock"
ACTOR = "slot-worker"
TIMEOUT = 180
MAX_JOBS_PER_PASS = 3

SESSION = "__Secure-next-auth.session-token"


def load_config() -> dict:
    info = os.stat(CONFIG_PATH, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise SystemExit('worker config must be a regular 0600 file')
    with open(CONFIG_PATH, encoding="utf-8") as handle:
        config = json.load(handle)
    if not config.get("db") or not (config.get("relay_socks") or config.get('slot_routes')):
        raise SystemExit("config 缺 db 或 slot_routes")
    relays = config.get('relay_socks') or {k:v['relay_socks'] for k,v in config['slot_routes'].items() if v.get('relay_socks')}
    if isinstance(relays, dict):
        for slot_id, url in relays.items():
            if not str(url).startswith("socks5h://"):
                raise SystemExit(f"槽位 {slot_id} 的出口必须是 socks5h://")
    elif not str(relays).startswith("socks5h://"):
        raise SystemExit("relay_socks 必须是 socks5h://")
    # **必须是 socks5h**：中继只是一条 TCP 转发，DNS 要交给代理那一端
    # （槽位的 ssh -D）。用 socks5:// 时 curl 本地解析，取到 IPv6 地址之后
    # 握手就断——实测 chatgpt.com 必现，而 api.ipify.org 恰好是 IPv4 所以看起来是通的。
    return config


def key_for(config: dict, base: str) -> str:
    key = (config.get("webchat") or {}).get(base.rstrip("/"))
    if not key:
        raise RuntimeError(f"没有为 {base} 配置 webchat key")
    return key


def relay_for(config: dict, slot_id: str) -> str:
    """这个槽位该走的出口中继。

    `relay_socks` 可以是字符串（单槽位部署的旧配置），也可以是
    `{slot_webchat_id: url}`：多个槽位的出口不同时，统一用一条中继会把
    镜像的出网绑到错误的出口上——而会话是在另一条出口上创建的。
    """
    relay = config.get("relay_socks")
    if isinstance(relay, dict):
        relay = relay.get(slot_id)
    if not relay:
        raise RuntimeError(f"槽位 {slot_id} 没有配出口中继")
    if not str(relay).startswith("socks5h://"):
        raise RuntimeError("出口中继必须是 socks5h://")
    return str(relay)


def export_session(base: str, slot: str, key: str) -> dict:
    """调 webchat 导出。返回体里有 cookie——调用方不得打印它。"""
    url = f"{base.rstrip('/')}/admin/slots/{urllib.parse.quote(slot)}/export"
    request = urllib.request.Request(
        url, data=b"", method="POST",
        headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:
            payload = json.load(answer)
    except urllib.error.HTTPError as error:
        # 只说状态码。响应体里可能有 cookie（异常处理器不会带，但别赌）。
        raise RuntimeError(f"webchat 导出 HTTP {error.code}") from None
    except urllib.error.URLError as error:
        raise RuntimeError(f"webchat 不可达：{error.reason}") from None
    if not isinstance(payload, dict):
        raise RuntimeError("导出回复不是对象")
    return payload


def session_token(cookies: list[dict]) -> str:
    """把浏览器的会话 cookie 拼成导入器认的形状。

    NextAuth 把大于 4 KB 的 JWE 拆到 `.0` / `.1` 两个名字下；导入器与镜像
    都认 `sess-<块0>|||<块1>`。整段塞进裸名字里上游读不了。
    """
    whole = [c for c in cookies if c.get("name") == SESSION]
    if whole:
        return "sess-" + str(whole[0].get("value") or "")
    pieces = [c for c in cookies
              if str(c.get("name") or "").startswith(SESSION + ".")]
    pieces.sort(key=lambda c: int(str(c.get("name")).rsplit(".", 1)[1]))
    return "sess-" + "|||".join(str(c.get("value") or "") for c in pieces)


def fingerprint_of(user_agent: str) -> str:
    """把浏览器 UA 映射到 curl_cffi 认识的 Firefox 版本。

    会话是 Camoufox（Firefox）创建的，TLS 指纹就该是 Firefox 的；用 chrome
    的资料去发一个 Firefox 会话，是把自己的不一致写进请求里。
    """
    return identity.fingerprint_of(user_agent)


def export_facts_on(conn, job):
    if not slots.current_job_on(conn, job, clock.now()):
        raise RuntimeError("export_job_expired")
    row = accounts.get_on(conn, job["account_id"])
    if row["status"] != "active":
        raise RuntimeError("account_unavailable")
    facts = {k: row[k] for k in ("slot_id", "slot_webchat_id", "slot_webchat", "tier",
        "revision", "serving_revision", "binding_revision", "egress_id", "client_egress_id")}
    facts["credential_version"] = conn.execute("SELECT COALESCE(MAX(version),0) FROM account_credentials WHERE account_id=?",
                                              (job["account_id"],)).fetchone()[0]
    if row["client_profile_source"] == "linux-chrome":
        snapshot = chrome_imports.require_slot_on(conn, row["slot_id"], row["tier"], clock.now())
        chrome_imports.require_profile_on(conn, row["slot_id"], row["slot_webchat_id"], job["account_id"])
        facts["slot_revision"] = snapshot["revision"]
        facts["slot_egress"] = snapshot["egress_id"]
        egress = conn.execute("SELECT url,state,exit_ip,timezone FROM egress WHERE egress_id=?", (snapshot["egress_id"],)).fetchone()
        facts["route"] = tuple(egress)
    return facts


def apply_export(db: Db, config: dict, job, payload: dict, egress_id: str,
                 timezone: str, expected: tuple[str, int] | None = None) -> int:
    account_id = job["account_id"]
    if not db.read_now(lambda c: slots.current_job_on(c, job, clock.now())):
        raise RuntimeError("export job expired")
    captured = db.read_now(lambda c: export_facts_on(c, job))
    if isinstance(expected, dict) and captured != expected:
        raise RuntimeError("export_facts_changed")
    jar = export_validation.validate_cookies(payload)
    cookies = payload["cookies"]
    cookie_expires = jar.expires
    user_agent = str(payload.get("user_agent") or "")
    if not user_agent:
        raise RuntimeError("export user agent missing")
    registered = db.read_now(lambda c: accounts.get_on(c, account_id))
    if payload.get('client_profile'):
        profile_data, jar = linux_chrome.capture_profile(payload, timezone)
        from mirror.import_validation import validate
        proof = asyncio.run(validate(payload, profile_data, jar,
            db.read_now(lambda c:c.execute('SELECT url FROM egress WHERE egress_id=?',(egress_id,)).fetchone())[0],
            account_id, registered['tier'],payload.get('exit_ip','')))
        jar=proof['jar']
        cookie_expires=proof.get('cookie_expires', {})
        fresh=identity.Profile(**profile_data)
        user_agent=fresh.user_agent
    else:
        if registered['client_profile_source']=='linux-chrome':
            raise RuntimeError('captured Linux Chrome profile required')
        export_validation.verify_identity(payload, account_id, jar, user_agent,
            relay_for(config, registered["slot_webchat_id"]))
        device = str(jar.get("oai-did") or payload.get("device_id") or "")
        fresh = identity.slot_profile(account_id, timezone, payload, device_id=device)
    token = '' if payload.get('client_profile') else session_token(cookies)
    # 设备号：VM 浏览器的 oai-did 就是这台机器的身份；导出里带了就用它。
    def work(conn):
        now = clock.now()
        if export_facts_on(conn, job) != captured:
            raise RuntimeError("export_facts_changed")
        row = accounts.get_on(conn, account_id)
        if not slots.current_job_on(conn, job, now):
            raise RuntimeError("导出作业已失效")
        if row["status"] != "active":
            raise RuntimeError("号不在用，跳过导出")
        # 导出期间换绑/换号：这份结果属于旧绑定，不能写进新绑定。
        if expected is not None and not isinstance(expected, dict):
            slot_id, revision = expected
            if (str(row["slot_id"] or "") != slot_id
                    or int(row["serving_revision"]) != int(revision)):
                raise RuntimeError("导出期间槽位绑定变了，丢弃这次结果")
        # **普通刷新不重新定义这台机器。** 已建档的号保留原档案：浏览器升级、
        # 设备 cookie 变化只记一次审计，不悄悄改身份（改身份要显式重新生成）。
        existing = identity.from_row(row)
        profile = fresh if payload.get('client_profile') else existing or fresh
        drift = ""
        if existing is not None and (
                existing.user_agent != fresh.user_agent
                or existing.device_id != fresh.device_id
                or existing.timezone != fresh.timezone):
            drift = ("；已核验并采用真实捕获档案" if payload.get('client_profile')
                     else "；观测到 UA/设备/时区变化，保留原档案")
        version = accounts.put_credentials_on(
            conn, account_id, session_token=token, access_token="",
            jar=jar, user_agent=user_agent, originator="chatgpt.com", at=now,
            cookie_expires=cookie_expires)
        updated = conn.execute(
            """UPDATE accounts SET egress_id=?, fingerprint=?, slot_state='ready',
                                   serving_revision=serving_revision+1,
                                   client_profile=?, client_profile_at=?,
                                   client_egress_id=?
               WHERE account_id=? AND slot_id=? AND serving_revision=?""",
            (egress_id, profile.fingerprint, profile.as_json(), now,
             egress_id, account_id,
             str(row["slot_id"] or ""), int(row["serving_revision"]))).rowcount
        if updated != 1:
            raise RuntimeError("导出提交时绑定被并发修改，丢弃这次结果")
        audit.record_on(conn, ACTOR, audit.SLOT_EXPORT, account_id,
                        f"槽位导出，凭据 v{version}；档案 {profile.fingerprint}"
                        f" / {profile.timezone}{drift}", now)
        if not slots.finish_on(conn, job["id"], True, f"凭据 v{version}", clock.now(),
                               worker_token=job["worker_token"]):
            raise RuntimeError("export_job_expired")
        return version

    return db.write_now(work)


def _timezone_for(db: Db, egress_id: str, payload: dict) -> str:
    """出口时区：配置里有就用；没有就查一次导出里的出口 IP 并固化。

    这是「建档时探测一次」。查不到就**拒绝这次导出**——猜一个时区等于给
    这个号配了一个假的身份锚点，而它看起来会是配好的。
    """
    egress = db.read_now(lambda c: one(
        c, "SELECT exit_ip, timezone FROM egress WHERE egress_id=?", egress_id))
    timezone = str(egress["timezone"] or "") if egress is not None else ""
    exit_ip = str(payload.get("exit_ip") or "")
    if timezone:
        if exit_ip and egress is not None and not egress["exit_ip"]:
            db.write_now(lambda c: c.execute(
                "UPDATE egress SET exit_ip=?, probed_at=? WHERE egress_id=?",
                (exit_ip, clock.now(), egress_id)))
        return timezone
    found = geo.lookup(exit_ip) if exit_ip else None
    if found is None:
        raise RuntimeError("出口时区未知：导出里没有 exit_ip 或地理查询失败")
    db.write_now(lambda c: c.execute(
        """UPDATE egress SET exit_ip=?, timezone=?, probed_at=?
           WHERE egress_id=?""",
        (exit_ip, found["timezone"], clock.now(), egress_id)))
    return str(found["timezone"])


def _run_keepalive(db: Db, config: dict, job) -> None:
    """Refresh cookies for one account by triggering a Chrome capture.

    This is intentionally thin: it reuses the full capture + apply_export
    path that the normal import flow uses, so credentials are validated and
    written in exactly the same way.  The only difference is that we do not
    treat a profile_busy error as a hard failure — if the slot is in use by a
    real user we simply defer and let the scheduler retry next cycle.
    """
    slot_webchat_id = json.loads(job["payload_json"])["ref"]
    try:
        row = db.read_now(lambda c: c.execute(
            "SELECT account_id, slot_id, slot_webchat, slot_webchat_id, tier "
            "FROM accounts WHERE slot_webchat_id=? AND status='active'",
            (slot_webchat_id,)).fetchone())
        if row is None:
            raise RuntimeError("account_not_found")
        account_id = row["account_id"]
        slot_id = str(row["slot_id"] or "")
        snapshot = db.read_now(lambda c: chrome_imports.require_slot_on(
            c, slot_id, row["tier"], clock.now()))
        route = chrome_transport.route(slot_id, config.get("chrome_config"))
        payload = asyncio.run(chrome_transport.request(
            route, "POST",
            "/profiles/" + slot_webchat_id + "/capture",
            {"slot_id": slot_id,
             "timezone": snapshot["proxy_timezone"],
             "proxy_id": snapshot["proxy_id"],
             "proxy_url": db.read_now(lambda c: c.execute(
                 "SELECT url FROM egress WHERE egress_id=?",
                 (snapshot["egress_id"],)).fetchone())[0]}))
        if payload.get("exit_ip") != snapshot["exit_ip"]:
            raise RuntimeError("exit_ip_mismatch")
        # Build a minimal job-shaped dict so apply_export can finish_on it.
        fake_job = {"account_id": account_id, "id": job["job_id"],
                    "job_id": job["job_id"], "lease_owner": job["lease_owner"],
                    "worker_token": job["lease_owner"]}
        apply_export(db, config, fake_job, payload,
                     snapshot["egress_id"], snapshot["proxy_timezone"])
        print(f"keepalive ok account={account_id[:8]}… "
              f"exit={payload.get('exit_ip') or '-'}")
    except Exception as error:          # noqa: BLE001
        err = str(error)
        if err == "profile_busy":
            db.write_now(lambda c: slots.defer_on(c, job, clock.now()))
            return
        def fail(conn):
            now = clock.now()
            if not slots.current_job_on(conn, job, now):
                return
            slots.finish_on(conn, job["id"], False, "keepalive_failed", now,
                            worker_token=job["worker_token"])
        db.write_now(fail)
        print(f"keepalive failed account={slot_webchat_id} {err}",
              file=sys.stderr)


def run_job(db: Db, config: dict, job) -> None:
    try:
        with deadline(job["lease_until"]):
            _run_job(db, config, job)
    except ValueError:
        # Deadline expiration has no authority to publish a failure over new work.
        return


def _run_job(db: Db, config: dict, job) -> None:
    try:
        if job["kind"] == "chrome.keepalive":
            _run_keepalive(db, config, job)
            return
        if job["kind"] != slots.EXPORT:
            raise RuntimeError(f"不认识的作业 {job['kind']}")
        expected = db.read_now(lambda c: export_facts_on(c, job))
        def read(conn):
            return accounts.get_on(conn, job["account_id"])
        row = db.read_now(read)
        if row['client_profile_source'] != 'linux-chrome':
            raise ValueError('recovery_migration_required')
        if not row["slot_webchat"] or not row["slot_webchat_id"]:
            raise RuntimeError("号上没有配 webchat 地址/槽位名")
        row["slot_webchat"].rstrip("/")
        slot_id = str(row["slot_id"] or "")
        snapshot=db.read_now(lambda c: chrome_imports.require_slot_on(c,slot_id,row['tier'],clock.now()))
        route=chrome_transport.route(slot_id,config.get('chrome_config'))
        db.read_now(lambda c: export_facts_on(c, job))
        payload=asyncio.run(chrome_transport.request(route,'POST','/profiles/'+row['slot_webchat_id']+'/capture',
            {'slot_id':slot_id,'timezone':snapshot['proxy_timezone'], 'proxy_id':snapshot['proxy_id'], 'proxy_url': expected['route'][0]}))
        if payload.get('exit_ip') != snapshot['exit_ip']:
            raise RuntimeError('exit_ip_mismatch')
        egress_id = snapshot['egress_id']
        timezone = snapshot['proxy_timezone']
        version = apply_export(db, config, job, payload, egress_id, timezone,
                               expected=expected)
        print(f"export ok account={job['account_id'][:8]}… v{version} "
              f"tz={timezone} exit={payload.get('exit_ip') or '-'}")
    except Exception as error:                     # noqa: BLE001
        detail = str(error) if str(error) in ("recovery_migration_required", "chrome_service_unreachable", "chrome_service_timeout", "slot_unavailable", "export_invalid", "exit_ip_mismatch", "chrome_runtime_failed", "chrome_config_invalid") else "export_failed"
        if str(error) == "profile_busy":
            db.write_now(lambda c: slots.defer_on(c, job, clock.now()))
            return
        def fail(conn):
            now = clock.now()
            if not slots.current_job_on(conn, job, now):
                return
            if slots.finish_on(conn, job["id"], False, detail, now,
                               worker_token=job["worker_token"]):
                slots.set_slot_state_on(conn, job["account_id"], "recovery_migration_required" if detail == "recovery_migration_required" else "recovery_failed")
        db.write_now(fail)
        print(f"export failed account={job['account_id'][:8]}… {detail}",
              file=sys.stderr)


def execute_host(config, job, guard_handle=None):
    retained = guard_handle.detach() if guard_handle is not None else None
    db = Db(config["db"])
    try:
        chrome_worker.execute(db, config, job)
    finally:
        db.close()
        if retained is not None:
            os.close(retained)


def run_host_jobs(db, config, kinds):
    import multiprocessing
    from multiprocessing.reduction import DupFd

    from mirror_control.public_pool_guard import inherited_fds
    guard_fds = inherited_fds()
    workers = []
    try:
        for _ in range(5):
            job = db.write_now(lambda c: slot_observability.claim_on(c, clock.now(), kinds=kinds))
            if job is None:
                break
            child = multiprocessing.get_context("spawn").Process(target=execute_host, args=(config, job, DupFd(guard_fds[0]) if guard_fds else None))
            child.start()
            workers.append(child)
        for child in workers:
            child.join(timeout=310)
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
                if child.is_alive():
                    child.kill()
                    child.join()
    finally:
        for child in workers:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)


def main() -> int:
    parser=argparse.ArgumentParser(description='Host slot synchronization and Linux Chrome import worker')
    parser.add_argument('--apply',action='store_true',help='Process configured queues; default is preview only')
    parser.add_argument('--lane', choices=('all','sync','browser','export'), default='all')
    args=parser.parse_args()
    if not args.apply:
        print('dry-run: would synchronize snapshots and process slot/Chrome jobs; no configuration or secrets read')
        return 0
    config = load_config()
    db = Db(config["db"])
    db.migrate()
    lock = open(LOCK_PATH + "." + args.lane, "w")                  # noqa: SIM115
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0

    now = clock.now()
    if args.lane in ('all', 'sync'):
        db.write_now(lambda conn: chrome_worker.schedule_on(conn, now))
    kinds = tuple(k for k in slot_observability.KINDS
                  if args.lane == 'all' or (k.startswith('slot.') if args.lane == 'sync' else k.startswith('chrome.')))
    if args.lane != 'export':
        run_host_jobs(db, config, kinds)
    # The export queue captures managed Chrome profiles, including commercial
    # keepalive. Switching the inventory observer must not turn it off.
    if args.lane in ('all', 'export'):
        db.write_now(lambda conn: slots.recover_on(conn, now))
        db.write_now(lambda conn: slots.quarantine_legacy_exports_on(conn, now))
        for _ in range(MAX_JOBS_PER_PASS):
            job = db.write_now(lambda conn: slots.claim_next_on(conn, clock.now()))
            if job is None:
                break
            run_job(db, config, job)
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
