"""快档 E2E 的编排器：铺场 → 按需拉起浏览器 → 跑 journey → 收单。

    python carpool/tools/run_e2e.py --tier smoke --scenario site,chat,order
    python carpool/tools/run_e2e.py --scenario chat --browser jump
    python carpool/tools/run_e2e.py --no-prestate --sid-dir /tmp/e2e-sids

它只管编排；页面动作在 `_e2e_journey.py`，共用能力在 `fastlib.py`。
严格档不在这里——发布前的逐步走查继续用 `tools/walk_*.py`，两者并存。

**凭据只以文件路径出现**：sid 从容器里读出来直接写 0600 文件，不进日志、
不进命令行、不打印。跑完删掉。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import fcntl
import json
import os
import pathlib
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
JOURNEY = HERE / "_e2e_journey.py"

# 编排器自己也要拿席位锁：浏览器在 journey 之前就起来了，锁必须包住
# 「起浏览器 + 跑 journey」整段，否则两条同席位的 run 会各起一个浏览器，
# 到 journey 里才互踩。
sys.path.insert(0, str(HERE))
import fastlib                                                   # noqa: E402
RUNS = pathlib.Path(os.environ.get("E2E_ARTIFACTS") or "/tmp/e2e-runs")

# 一个场景一个席位。**不能共用**：同一个号同时跑两条会互相踩输入框和限流。
# chat1/chat2 是同一辆车上的两个座位（账面上同号、逻辑上两个人），
# chat3 在另一辆车上——同号并发发消息只留一条（chat），其余只读页面。
SEATS = {"site": "chat2", "chat": "chat1", "order": "chat3"}
SEAT_PROFILES = frozenset(SEATS.values())
BUMP = {"site": "/dashboard", "chat": "/dashboard", "order": "/store"}

SSH_KEY = os.environ.get("E2E_SSH_KEY", str(pathlib.Path.home() / ".ssh" / "chatshare_deploy"))
SSH_HOST = ""
ENVIRONMENT = None
JUMP_KEY = os.environ.get("E2E_JUMP_KEY", "/tmp/jumpkey")
JUMP_HOST = os.environ.get("E2E_JUMP_HOST", "root@155.103.118.155")
JUMP_CHROME = os.environ.get("E2E_JUMP_CHROME", "/usr/bin/google-chrome")
JUMP_USER = os.environ.get("E2E_JUMP_USER", "e2e")
JUMP_SEAT_PORT = {"chat1": 9301, "chat2": 9302, "chat3": 9303}


def say(message: str) -> None:
    print(message, flush=True)


@contextlib.contextmanager
def staging_lock(where: pathlib.Path):
    """铺场互斥，**阻塞等待**。clean/stage 动的是所有走查席位的票，两个 run
    同时铺会互相把对方正要用的票收掉；这里等一会儿比报错好。"""
    where.mkdir(parents=True, exist_ok=True)
    handle = open(where / "staging.lock", "w")                 # noqa: SIM115
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(Exception):
            fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


# ---------------------------------------------------------------- 远端


def ssh(command: str, key: str = SSH_KEY, host: str | None = None,
        timeout: float = 120) -> subprocess.CompletedProcess:
    host = host or SSH_HOST
    if not host:
        raise RuntimeError("E2E environment not bound")
    return subprocess.run(
        ["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, command],
        capture_output=True, text=True, timeout=timeout)


def docker(command: str, timeout: float = 120) -> subprocess.CompletedProcess:
    if ENVIRONMENT is None:
        raise RuntimeError("E2E mutation environment not verified")
    return ssh("sudo docker exec " + shlex.quote(ENVIRONMENT["container"]) + " " + command, host=ENVIRONMENT["ssh_host"], timeout=timeout)


def bind_environment(path: str, base: str, chat: str) -> None:
    """A single descriptor binds web origins, SSH, container and database identity."""
    global ENVIRONMENT, SSH_HOST
    ENVIRONMENT = None
    data = json.loads(pathlib.Path(path).read_text())
    required = {"environment_id", "base", "chat", "ssh_host", "container", "db_path"}
    if not required <= data.keys() or any(not isinstance(data[k], str) or not data[k] for k in required):
        raise ValueError("incomplete E2E environment")
    if data["environment_id"] in {"production", "prod"}:
        raise ValueError("production staging is disabled in this runner")
    if (data["base"], data["chat"]) != (base, chat):
        raise ValueError("E2E URL/environment mismatch")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", data["container"]):
        raise ValueError("invalid container")
    # The only SSH operation before verification is a read-only identity probe.
    result = ssh("sudo docker exec " + shlex.quote(data["container"]) +
                 " python -m carpool.e2e_identity", host=data["ssh_host"])
    if result.returncode != 0:
        raise ValueError("E2E identity unavailable")
    observed = json.loads(result.stdout)
    if observed != {k: data[k] for k in ("environment_id", "base", "chat", "db_path")}:
        raise ValueError("E2E remote identity mismatch")
    SSH_HOST = data["ssh_host"]
    ENVIRONMENT = data


def prestate(labels: list[str], where: pathlib.Path) -> None:
    """把测试账号与命中会话准备好；sid 落到本地 0600 文件。

    **先试 `stage`，只有铺不开才 `clean` 重来。** 无条件 clean 会把另一个同时
    在跑的 E2E 的席位一起收掉——它的 journey 正坐在上面，于是失败在它那边，
    而原因在这一次的铺场里。上一次崩溃留下的满车才需要 clean。
    """
    steps = ["python -m carpool.stage_acceptance stage"]
    got = docker(steps[0])
    for attempt in range(2):
        if got.returncode == 0 or "database is locked" not in (got.stderr or ""):
            break
        time.sleep(2 + attempt * 3)
        got = docker(steps[0])
    if got.returncode != 0:
        say("  铺不开，先收场再铺")
        steps = ["python -m carpool.stage_acceptance clean",
                 "python -m carpool.stage_acceptance stage"]
    steps.append("python -m carpool.walk_sessions " + " ".join(labels))

    for step in steps:
        got = docker(step)
        for attempt in range(2):
            # 生产库上偶尔会撞上另一笔写事务（后台任务/备份），10 秒 busy
            # timeout 不够时 sqlite 直接报 locked。铺场是幂等的，重跑一次即可。
            if got.returncode == 0 or "database is locked" not in (got.stderr or ""):
                break
            time.sleep(2 + attempt * 3)
            got = docker(step)
        if got.returncode != 0:
            raise SystemExit(f"铺场失败：{step}\n{got.stdout}\n{got.stderr}")
        tail = (got.stdout or "").strip().splitlines()[-1:]
        say("  " + (tail[0] if tail else step))

    for label in labels:
        got = docker(f"cat /state/walks/{label}.sid")
        sid = (got.stdout or "").strip()
        if got.returncode != 0 or not sid:
            raise SystemExit(f"取不到 {label} 的会话：{got.stderr.strip()[:200]}")
        path = where / f"{label}.sid"
        path.write_text(sid + "\n", encoding="utf-8")
        path.chmod(0o600)
    (where / "environment.json").write_text(json.dumps({k: ENVIRONMENT[k] for k in ("environment_id", "base", "chat", "db_path")}))
    say(f"  会话文件：{where}（{'/'.join(labels)}）")


def close_order(order_id: str) -> None:
    """立即关单，把席位放回去。测试订单不该占座，也不该等 15 分钟。"""
    if ENVIRONMENT is None:
        raise RuntimeError("E2E cleanup environment not verified")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", order_id):
        raise ValueError("invalid cleanup order")
    code = (
        "import sqlite3,sys,time;"
        "c=sqlite3.connect(sys.argv[1],timeout=10);"
        "n=c.execute(\"UPDATE orders SET status='closed',closed_at=?,hold_seat='',hold_account_id=''"
        " WHERE order_id=? AND status='pending'\",(int(time.time()),sys.argv[2])).rowcount;"
        "c.commit();"
        "row=c.execute(\"SELECT status,hold_seat,hold_account_id FROM orders WHERE order_id=?\",(sys.argv[2],)).fetchone();"
        "print('closed' if n==1 and row==('closed','','') else 'failed')"
    )
    got = docker("python -c " + shlex.quote(code) + " " + shlex.quote(ENVIRONMENT["db_path"])
                 + " " + shlex.quote(order_id), timeout=30)
    if got.returncode != 0 or got.stdout.strip() != "closed":
        raise RuntimeError("E2E order cleanup failed")


# ---------------------------------------------------------------- 浏览器


def find_chrome() -> str:
    if os.environ.get("E2E_CHROME"):
        return os.environ["E2E_CHROME"]
    for candidate in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                      shutil.which("google-chrome"), shutil.which("chromium"),
                      shutil.which("chromium-browser")):
        if candidate and pathlib.Path(candidate).exists():
            return candidate
    raise SystemExit("找不到 Chrome；用 E2E_CHROME 指定可执行文件")


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_cdp(port: int, timeout: float = 25.0, proc: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/json/version"
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"浏览器启动即退出（端口 {port}），看 /tmp/e2e-chrome-*.log")
        try:
            with urllib.request.urlopen(url, timeout=1) as answer:
                if answer.status == 200:
                    return
        except Exception:                                      # noqa: BLE001
            pass
        time.sleep(0.2)
    raise RuntimeError(f"等不到 CDP 端口 {port}")


@contextlib.contextmanager
def local_browser(seat: str):
    """专用 headless Chrome + 持久 profile（按席位）。缓存靠它跨轮留下来。"""
    port = free_port()
    profile = pathlib.Path("/tmp/e2e-profiles") / seat
    profile.mkdir(parents=True, exist_ok=True)
    os.chmod(profile, 0o700)
    log_path = pathlib.Path(f"/tmp/e2e-chrome-{seat}.log")
    log = open(log_path, "ab")                                 # noqa: SIM115
    args = ["--headless=new", f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}", "--no-first-run",
            "--no-default-browser-check", "--disable-gpu",
            "--window-size=1470,956", "about:blank"]
    proc = subprocess.Popen([find_chrome(), *args], stdout=log, stderr=log)
    try:
        try:
            wait_cdp(port, proc=proc)
        except RuntimeError:
            # 老一点的 Chrome 不认 --headless=new，退回 --headless。
            proc.terminate()
            with contextlib.suppress(Exception):
                proc.wait(5)
            proc = subprocess.Popen([find_chrome(), "--headless", *args[1:]],
                                    stdout=log, stderr=log)
            wait_cdp(port, proc=proc)
        yield port
    finally:
        with contextlib.suppress(Exception):
            proc.terminate()
            proc.wait(10)
        with contextlib.suppress(Exception):
            proc.kill()
        log.close()


@contextlib.contextmanager
def jump_browser(seat: str):
    """在跳板上按需拉起 headless Chromium，SSH 隧道把 CDP 映射回本机。

    跳板上**不常驻**：每次用的时候起、用完杀。域名用 `--host-resolver-rules`
    指到 127.0.0.1，所以走的是跳板自己的 443（TLS/缓存/WS 都覆盖到）。
    """
    remote_port = JUMP_SEAT_PORT[seat]
    local_port = free_port()
    profile = f"/var/lib/e2e/{seat}"
    unit = f"e2e-chrome-{remote_port}"
    rules = ",".join(f"MAP {host} 127.0.0.1" for host in (
        "chatshare.tv", "www.chatshare.tv", "chat.chatshare.tv",
        "next.chatshare.tv", "dil.chatshare.tv"))
    # **用 systemd-run，不要在 SSH 里 `nohup ... &`。** 实测：后台进程虽然
    # 起来了（CDP 已可连），SSH 通道却一直不关，`subprocess.run` 会挂到超时，
    # 看起来像 journey 超时（而且错误里写的是 journey 的超时值，误导）。
    # systemd-run 让浏览器进自己的 unit，SSH 3 秒内返回，停止也有了名字。
    start = (
        f"mkdir -p {profile} && chown -R {JUMP_USER}:{JUMP_USER} {profile} && chmod 700 {profile} && "
        f"systemctl stop {unit} 2>/dev/null || true; "
        f"systemd-run --unit={unit} --collect --uid={JUMP_USER} --gid={JUMP_USER} "
        f"--setenv=HOME=/home/{JUMP_USER} {JUMP_CHROME} --headless=new "
        f"--no-sandbox --disable-dev-shm-usage --no-first-run "
        f"--remote-debugging-port={remote_port} "
        f"--user-data-dir={profile} --host-resolver-rules='{rules}' "
        f"--window-size=1470,956 about:blank"
    )
    got = ssh(start, key=JUMP_KEY, host=JUMP_HOST)
    if got.returncode != 0:
        raise SystemExit(
            "跳板上拉不起浏览器：" + (got.stderr or got.stdout).strip()[:300]
            + "\n先跑 deploy/e2e/install-jump-browser.sh（或检查 E2E_JUMP_CHROME）。")

    tunnel = subprocess.Popen(
        ["ssh", "-i", JUMP_KEY, "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
         "-N", "-L", f"{local_port}:127.0.0.1:{remote_port}", JUMP_HOST],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        wait_cdp(local_port)
        yield local_port
    finally:
        with contextlib.suppress(Exception):
            tunnel.terminate()
            tunnel.wait(10)
        ssh(f"systemctl stop {unit} 2>/dev/null || true",
            key=JUMP_KEY, host=JUMP_HOST)


# ---------------------------------------------------------------- journey


def browser_for(mode: str, seat: str):
    return jump_browser(seat) if mode == "jump" else local_browser(seat)


def run_journey(scenario: str, sid_file: pathlib.Path, mode: str, args) -> dict:
    seat = SEATS[scenario]
    started = time.monotonic()
    say(f"\n== {scenario} (席位 {seat}, {mode}) ==")
    env = os.environ.copy()
    env.update({
        "E2E_SCENARIO": scenario,
        "E2E_SEAT": seat,
        "E2E_SID_FILE": str(sid_file),
        "E2E_TOOLS": str(HERE),
        "E2E_BASE": args.base,
        "E2E_CHAT": args.chat,
        "E2E_ARTIFACTS": str(RUNS),
        "E2E_LOCK_DIR": args.lock_dir,
        # **一个席位一个 daemon。** browser-use 3.x 的 daemon 一旦连上默认浏览器，
        # 就不再理会 `BU_CDP_URL`——不换名字的话，journey 会跑进用户自己开着
        # 登录态的浏览器里（实测：18 个标签，包括后台的健康页），
        # 席位、cookie、缓存全部不是我们以为的那一份。
        "BU_NAME": f"e2e-{seat}",
    })
    try:
        with fastlib.seat_lock(seat):
            with browser_for(mode, seat) as port:
                env["BU_CDP_URL"] = f"http://127.0.0.1:{port}"
                got = subprocess.run(["browser-use"], input=JOURNEY.read_text(encoding="utf-8"),
                                     text=True, env=env, capture_output=True,
                                     timeout=args.timeout)
    except subprocess.TimeoutExpired:
        # 被超时杀掉时，journey 的 fail() 不会执行；它每一步都落过盘，
        # 这里把目录找回来，至少能指出最后完成到哪一步。
        return cleanup_result({"scenario": scenario, "ok": False, "elapsed": time.monotonic() - started,
                "error": f"超时 {args.timeout}s", "dir": latest_run_dir(scenario, seat)})
    except Exception as exc:                                   # noqa: BLE001
        return cleanup_result({"scenario": scenario, "ok": False, "elapsed": time.monotonic() - started,
                "error": str(exc)[:300], "dir": ""})
    finally:
        # 浏览器已经关了，daemon 留着只会握着一个死连接；下次换端口时
        # `BU_CDP_URL` 又只在 daemon 启动时读一次。
        with contextlib.suppress(Exception):
            subprocess.run(["browser-use", "--reload"], env=env,
                           capture_output=True, timeout=30)

    if got.stdout:
        for line in got.stdout.rstrip().splitlines():
            if not line.startswith("E2E_RESULT "):      # 给编排器读的，不必刷屏
                say(line)
    if got.stderr.strip():
        print("\n".join("  " + line for line in got.stderr.strip().splitlines()[-8:]),
              file=sys.stderr, flush=True)

    payload: dict = {}
    for line in reversed((got.stdout or "").splitlines()):
        if line.startswith("E2E_RESULT "):
            with contextlib.suppress(ValueError):
                payload = json.loads(line[len("E2E_RESULT "):])
            break

    elapsed = time.monotonic() - started
    ok = bool(payload.get("ok")) and got.returncode == 0
    result = {"scenario": scenario, "ok": ok, "elapsed": elapsed,
              "dir": payload.get("dir", ""),
              "error": payload.get("error", "") if not ok else "",
              "order_id": payload.get("order_id", "")}
    return cleanup_result(result)


def cleanup_result(result):
    if result["scenario"] != "order":
        return result
    order_id = result.get("order_id") or recover_order_id(result.get("dir", ""))
    if order_id:
        result["order_id"] = order_id
        try:
            close_order(order_id)
        except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            result["ok"] = False
            result["error"] = "cleanup failed: " + type(exc).__name__
    else:
        result["ok"] = False
        result["error"] = "cleanup order could not be verified"
    return result


ENV_FAILURES = ("座位票据没有生效", "/backend-api/me 返回")


def environment_failure(error: str) -> bool:
    return any(marker in (error or "") for marker in ENV_FAILURES)


def dump_failure(result: dict) -> None:
    """失败时把现场完整打出来：最后一步、所有步骤、控制台、失败请求。"""
    say("\n-- 失败详情 --")
    say("原因：" + (result.get("error") or "未知"))
    where = result.get("dir") or ""
    if not where:
        say("（没有轨迹目录）")
        return
    trace = pathlib.Path(where) / "trace.json"
    try:
        payload = json.loads(trace.read_text(encoding="utf-8"))
        for step in payload.get("steps") or []:
            say(f"  {step.get('t_ms', 0):>7}ms  {step.get('name')}  "
                f"{step.get('url', '')}")
    except (OSError, ValueError):
        say("（trace.json 读不到）")
    for name, lines in (("console.txt", 20), ("failed_requests.txt", 20)):
        path = pathlib.Path(where) / name
        try:
            body = path.read_text(encoding="utf-8").strip().splitlines()
            if body:
                say(f"  {name}:")
                for line in body[-lines:]:
                    say("    " + line[:200])
        except OSError:
            pass
    say("  产物：" + where)


def reset_profile(mode: str, seat: str) -> None:
    """重试前丢掉这个席位的浏览器 profile（cookie / 缓存 / 登录态）。

    只在同一个席位自己的目录上动；席位锁保证此时没有别的 run 在用它。
    """
    if seat not in SEAT_PROFILES:
        return
    if mode == "jump":
        ssh(f"rm -rf -- {shlex.quote('/var/lib/e2e/' + seat)}",
            key=JUMP_KEY, host=JUMP_HOST)
    else:
        shutil.rmtree(pathlib.Path("/tmp/e2e-profiles") / seat, ignore_errors=True)


def latest_run_dir(scenario: str, seat: str) -> str:
    """某席位最近一次运行的轨迹目录（超时被杀时，journey 没机会回报路径）。"""
    runs = sorted(RUNS.glob(f"*-{scenario}-{seat}"))
    return str(runs[-1]) if runs else ""


def run_with_retries(scenario: str, sid_file: pathlib.Path, mode: str, args) -> dict:
    """失败重试一次。镜像重建会让 60 秒的座位票据失效——那是环境，不是被测功能。

    只重试整条 journey（重新 `/chat/enter` 拿新票据），不在同一条会话里重发：
    新票据进的是新会话，第一条消息，不会把「第二条消息」那个老问题混进来。
    """
    attempts: list[dict] = []
    for attempt in range(args.retries + 1):
        if attempt:
            if not environment_failure(attempts[-1]["error"]):
                # 只有「环境原因」值得重试：座位票据被镜像重启作废。产品错误的
                # 重试只会掩盖第一次的真实失败，并把耗时翻倍。
                return attempts[-1]
            say(f"  {scenario}: 第 {attempt + 1} 次尝试"
                f"（上一次：{attempts[-1]['error'] or '失败'}）")
            # 第一次失败可能是 profile 被上一轮带坏（旧 cookie / 旧缓存 /
            # 半截登录态）。重试必须是**冷**的，否则同一份坏状态会再失败一次。
            reset_profile(mode, SEATS[scenario])
            time.sleep(2)
        result = run_journey(scenario, sid_file, mode, args)
        result["attempts"] = attempt + 1
        attempts.append(result)
        if result["ok"]:
            return result
    return attempts[-1]


def recover_order_id(trace_dir: str) -> str:
    if not trace_dir:
        return ""
    path = pathlib.Path(trace_dir) / "trace.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    for step in reversed(payload.get("steps") or []):
        match = re.search(r"/pay/([A-Za-z0-9_-]+)", str(step.get("url") or ""))
        if match:
            return match.group(1)
    return ""


# ---------------------------------------------------------------- main


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="快档 E2E（smoke）")
    parser.add_argument("--tier", default="smoke", choices=("smoke",),
                        help="严格档请用 tools/walk_*.py")
    parser.add_argument("--scenario", default="site,chat,order",
                        help="逗号分隔：site,chat,order")
    parser.add_argument("--browser", default="local", choices=("local", "jump"))
    parser.add_argument("--parallel", type=int, default=2, help="最多同时跑几条")
    parser.add_argument("--base", required=True)
    parser.add_argument("--chat", required=True)
    parser.add_argument("--environment", default="", help="环境描述 JSON，铺场必须提供")
    parser.add_argument("--sid-dir", default="", help="已有的 sid 文件目录（跳过铺场）")
    parser.add_argument("--no-prestate", action="store_true")
    parser.add_argument("--lock-dir", default=os.environ.get("E2E_LOCK_DIR", ""))
    parser.add_argument("--timeout", type=float, default=240)
    parser.add_argument("--retries", type=int, default=1,
                        help="失败重试次数（默认 1；镜像重建会让座位票据失效）")
    args = parser.parse_args(argv)

    scenarios = [name.strip() for name in args.scenario.split(",") if name.strip()]
    unknown = [name for name in scenarios if name not in SEATS]
    if not scenarios or len(set(scenarios)) != len(scenarios):
        parser.error("场景必须非空且不重复")
    if unknown:
        parser.error("未知场景：" + ",".join(unknown))
    if args.browser == "jump":
        parser.error("jump browser must use a separately verified operator workflow")
    if not args.environment:
        parser.error("所有场景必须提供 --environment；没有默认远端目标")
    try:
        bind_environment(args.environment, args.base, args.chat)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    if not args.lock_dir:
        args.lock_dir = "/run/e2e-locks" if os.path.isdir("/run") else "/tmp/e2e-locks"
    fastlib.LOCK_DIR = pathlib.Path(args.lock_dir)

    RUNS.mkdir(parents=True, exist_ok=True)
    temp_dir: tempfile.TemporaryDirectory | None = None
    if args.sid_dir:
        sid_dir = pathlib.Path(args.sid_dir)
        try:
            binding = json.loads((sid_dir / "environment.json").read_text())
            if binding != {k: ENVIRONMENT[k] for k in ("environment_id", "base", "chat", "db_path")}:
                raise ValueError("会话材料目标环境不匹配")
        except (OSError, ValueError):
            parser.error("会话材料缺少匹配的 environment.json")
    elif args.no_prestate:
        parser.error("--no-prestate 必须配 --sid-dir")
        raise AssertionError
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="e2e-sids-")
        sid_dir = pathlib.Path(temp_dir.name)
        sid_dir.chmod(0o700)
        say("铺场：")
        with staging_lock(pathlib.Path(args.lock_dir)):
            prestate(sorted({SEATS[name] for name in scenarios}), sid_dir)

    jobs = []
    for scenario in scenarios:
        sid_file = sid_dir / f"{SEATS[scenario]}.sid"
        if not sid_file.exists():
            parser.error(f"缺少场景材料：{scenario}")
        jobs.append((scenario, sid_file))

    started = time.monotonic()
    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
        futures = [pool.submit(run_with_retries, scenario, sid_file, args.browser, args)
                   for scenario, sid_file in jobs]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    total = time.monotonic() - started

    say("\n== 结果 ==")
    for item in sorted(results, key=lambda row: row["scenario"]):
        mark = "PASS" if item["ok"] else "FAIL"
        note = "" if item["ok"] else f"  {item['error']}"
        trace = f"  {item['dir']}" if item["dir"] else ""
        tries = f" (x{item['attempts']})" if item.get("attempts", 1) > 1 else ""
        say(f"{mark}  {item['scenario']:<6} {item['elapsed']:5.1f}s{tries}{note}{trace}")
        if not item["ok"]:
            dump_failure(item)
    say(f"总耗时 {total:.1f}s（{args.browser}，并行 {args.parallel}）")

    if temp_dir is not None:
        temp_dir.cleanup()
    return 0 if len(results) == len(scenarios) and results and all(item["ok"] for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
