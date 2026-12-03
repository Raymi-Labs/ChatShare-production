"""Private Linux Chrome runtime. Run behind TLS/internal routing; never public VNC.

One browser per service/VM; one persistent directory per account profile. All
children belong to this service. No Azure/relay/VM lifecycle commands exist here.
"""

import asyncio
import contextlib
import fcntl
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from capture import capture, enable_safe_diagnostics, phase
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from proxy_bridge import start as start_bridge

try:
    import cookie_sync  # same flat directory; absent only in stripped test envs
except ImportError:  # pragma: no cover
    cookie_sync = None  # type: ignore[assignment]

try:
    from chrome_pool import ChromePool
except ImportError:  # pragma: no cover
    ChromePool = None  # type: ignore[assignment,misc]

CAPTURE_TIMEOUT = 90


def load_config(path):
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("config_permissions")
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    if len(cfg.get("api_key", "")) < 32 or not cfg.get("slots"):
        raise ValueError("config_missing")
    for slot in cfg["slots"].values():
        ZoneInfo(slot["timezone"])
    return cfg


class Runtime:
    def __init__(self, cfg):
        self.cfg = cfg
        self.current = None
        self.lock = asyncio.Lock()
        self.processes = []
        self.bridge = None
        self.clients = set()
        self.root = Path(cfg["profiles_dir"]).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if stat.S_IMODE(self.root.stat().st_mode) & 0o077:
            raise ValueError("profile_root_permissions")
        self.instance_lock = open(self.root / ".runtime.lock", "a")
        fcntl.flock(self.instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    async def close(self):
        for ws in list(self.clients):
            with contextlib.suppress(Exception):
                await ws.close(code=1000)
        self.clients.clear()
        for proc in reversed(self.processes):
            if proc.poll() is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(asyncio.to_thread(proc.wait), 10)
                except TimeoutError:
                    proc.kill()
                    await asyncio.to_thread(proc.wait)
        self.processes = []
        if self.bridge:
            self.bridge.close()
            await self.bridge.wait_closed()
            self.bridge = None
        self.current = None

    def spawn(self, args, env=None):
        self.processes.append(
            subprocess.Popen(
                args,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )

    def usable(self):
        return bool(self.current and self.current["expires_at"] > time.time()
                    and len(self.processes) == 4
                    and all(p.poll() is None for p in self.processes))

    def ready(self):
        """Idle service readiness is separate from an active browser lease."""
        chrome = self.cfg.get("chrome", "/usr/bin/google-chrome")
        if any(shutil.which(name) is None for name in ("Xvfb", "x11vnc", "websockify")):
            return False
        try:
            result = subprocess.run([chrome, "--version"], capture_output=True,
                                    text=True, check=True, timeout=5)
            return (result.stdout.strip() == "Google Chrome " + self.cfg["chrome_version"]
                    and int(self.cfg["chrome_version"].split(".")[0]) in
                    (99,100,101,104,107,110,116,119,120,123,124,131,136,142,145,146,150)
                    and Path(self.cfg.get("novnc_dir", "/opt/chatshare-novnc"), "vnc.html").is_file())
        except (OSError, subprocess.SubprocessError, KeyError, ValueError):
            return False

    async def maintain(self):
        # Re-read under the lock: a queued check may refer to an old session.
        async with self.lock:
            if self.current and not self.usable():
                await self.close()

    async def open(self, data):
        if self.current:
            if not self.usable():
                await self.close()
            elif data.get("request_id") and all(
                self.current[k] == data.get(k)
                for k in ("request_id", "profile_id", "slot_id")
            ):
                return self.current
            else:
                raise ValueError("profile_busy")
        profile = data.get("profile_id", "")
        slot_id = data.get("slot_id", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", profile):
            raise ValueError("invalid_profile")
        slot = self.cfg["slots"].get(slot_id)
        if not slot or slot["timezone"] != data.get("timezone"):
            raise ValueError("timezone_route_mismatch")
        upstream = slot.get("upstream")
        if slot.get("proxy_id"):
            if data.get("proxy_id") != slot["proxy_id"]:
                raise ValueError("proxy_route_mismatch")
            route = urlsplit(str(data.get("proxy_url", "")))
            if route.scheme != "socks5h" or not route.hostname or not route.port or bool(route.username) != bool(route.password) or (not route.username and not slot.get('allow_public_noauth')):
                raise ValueError("proxy_route_invalid")
            upstream = {"host": route.hostname, "port": route.port, "username": unquote(route.username or ""), "password": unquote(route.password or "")}
            if not route.username: upstream['allow_public_noauth']=True
        if upstream is None:
            raise ValueError("proxy_route_missing")
        expires = int(data.get("expires_at", 0))
        if not time.time() < expires <= time.time() + 900:
            raise ValueError("session_expired")
        path = self.root / profile
        if path.is_symlink():
            raise ValueError("invalid_profile")
        path.mkdir(mode=0o700, exist_ok=True)
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise ValueError("profile_permissions")
        chrome = self.cfg.get("chrome", "/usr/bin/google-chrome")
        actual = await asyncio.to_thread(
            subprocess.run,
            [chrome, "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
        if actual.stdout.strip() != "Google Chrome " + self.cfg["chrome_version"]:
            raise ValueError("chrome_version_mismatch")
        major = int(self.cfg["chrome_version"].split(".")[0])
        if major not in (
            99,
            100,
            101,
            104,
            107,
            110,
            116,
            119,
            120,
            123,
            124,
            131,
            136,
            142,
            145,
            146,
            150,
        ):
            raise ValueError("chrome_version_unsupported")
        bridge_port = int(self.cfg.get("bridge_port", 11090))
        cdp = int(self.cfg.get("cdp_port", 9223))
        vnc = int(self.cfg.get("vnc_port", 5901))
        ws_port = int(self.cfg.get("websockify_port", 6081))
        display = ":" + str(int(self.cfg.get("display", 91)))
        env = {
            **os.environ,
            "DISPLAY": display,
            "TZ": slot["timezone"],
            "LANG": "zh_CN.UTF-8",
            "XDG_CONFIG_HOME": str(path / ".config"),
            "XDG_CACHE_HOME": str(path / ".cache"),
        }
        try:
            self.bridge = await start_bridge(upstream, bridge_port)
            self.spawn(
                ["Xvfb", display, "-screen", "0", "1440x1000x24", "-nolisten", "tcp"]
            )
            await asyncio.sleep(0.5)
            self.spawn(
                [
                    chrome,
                    "--user-data-dir=" + str(path),
                    "--remote-debugging-address=127.0.0.1",
                    "--remote-debugging-port=" + str(cdp),
                    "--proxy-server=socks5://127.0.0.1:" + str(bridge_port),
                    "--proxy-bypass-list=<-loopback>",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                    "--disable-quic",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--restore-last-session",
                    "--lang=zh-CN",
                    "--window-size=1400,950",
                    # Retain session-cookie restoration without reopening every
                    # ordinary tab in the persistent profile. A normal window
                    # created after --no-startup-window may restore tabs later.
                    "--app=https://chatgpt.com/",
                ],
                env,
            )
            self.spawn(
                [
                    "x11vnc",
                    "-display",
                    display,
                    "-localhost",
                    "-rfbport",
                    str(vnc),
                    "-forever",
                    "-nopw",
                    "-quiet",
                    "-noclipboard",
                ],
                env,
            )
            self.spawn(
                [
                    "websockify",
                    "--heartbeat=30",
                    "127.0.0.1:" + str(ws_port),
                    "127.0.0.1:" + str(vnc),
                ],
                env,
            )
            # Do not report ready just because subprocess creation succeeded.
            import httpx

            async with httpx.AsyncClient(trust_env=False) as client:
                for _ in range(40):
                    if any(p.poll() is not None for p in self.processes):
                        raise ValueError("chrome_start_failed")
                    try:
                        response = await client.get(
                            f"http://127.0.0.1:{cdp}/json/version", timeout=1
                        )
                        if response.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.25)
                else:
                    raise ValueError("chrome_start_timeout")
            self.current = {
                "session_id": secrets.token_hex(16),
                "profile_id": profile,
                "slot_id": slot_id,
                "request_id": data.get("request_id", ""),
                "expires_at": expires,
                "timezone": slot["timezone"],
                "cdp_port": cdp,
                "ws_port": ws_port,
                "major": major,
                "capturing": False,
            }
            return self.current
        except BaseException:
            await self.close()
            raise

    async def export(self):
        row = self.current
        if not self.usable():
            raise ValueError("session_expired")
        row["capturing"] = True
        try:
            for ws in list(self.clients):
                with contextlib.suppress(Exception):
                    await ws.close(code=1000)
            self.clients.clear()
            deadline = asyncio.timeout(CAPTURE_TIMEOUT)
            with phase('runtime.capture', deadline=deadline):
                async with deadline:
                    return await capture(row["cdp_port"], row["major"], row["timezone"])
        finally:
            row["capturing"] = False


async def _cookie_sync_background(cfg, runtime, pool=None):
    """Periodically sync Chrome cookies to checkpoint files.

    Exits silently when cfg lacks required fields or cookie_sync is unavailable.
    Cookie values are never logged.
    """
    if cookie_sync is None:
        return
    try:
        chrome_version_str = str(cfg.get("chrome_version", ""))
        chrome_major = int(chrome_version_str.split(".")[0]) if chrome_version_str else 0
        cdp_port = int(cfg.get("cdp_port", 0))
        profiles_dir = cfg.get("profiles_dir", "")
        if not chrome_major or not cdp_port or not profiles_dir:
            if pool is None:
                return
        state_dir = cfg.get("state_dir") or str(Path(profiles_dir).parent)
        checkpoint_dir = Path(state_dir) / "cookie-checkpoints"
        timezone = "UTC"
        for slot in cfg.get("slots", {}).values():
            tz = slot.get("timezone", "")
            if tz:
                timezone = tz
                break
    except Exception:
        return

    def get_active_accounts():
        if pool is not None:
            return pool.active_accounts()
        accounts = []
        current = runtime.current
        if current and current.get("account_id"):
            accounts.append({
                "account_id": current["account_id"],
                "version": current.get("version", 0),
                "origin": current.get("origin", "https://chatgpt.com/"),
                "cdp_port": cdp_port,
                "expected_chrome_major": chrome_major,
                "timezone": current.get("timezone", timezone),
            })
            return accounts
        try:
            if checkpoint_dir.is_dir():
                for f in checkpoint_dir.iterdir():
                    if f.suffix != ".json":
                        continue
                    try:
                        data = json.loads(f.read_text())
                        identity = data.get("identity", {})
                        account_id = identity.get("account_id")
                        if account_id:
                            accounts.append({
                                "account_id": account_id,
                                "version": identity.get("version", 0),
                                "origin": identity.get("origin", "https://chatgpt.com/"),
                                "cdp_port": cdp_port,
                                "expected_chrome_major": chrome_major,
                                "timezone": timezone,
                            })
                    except Exception:
                        pass
        except Exception:
            pass
        return accounts

    try:
        await cookie_sync.sync_loop(get_active_accounts, state_dir)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass


def create_app(cfg):
    runtime = Runtime(cfg)

    pool = None
    pool_config_path = cfg.get("pool_config") or os.environ.get("POOL_CONFIG")
    if pool_config_path and ChromePool is not None:
        try:
            with open(pool_config_path, encoding="utf-8") as _f:
                _pool_cfg = json.load(_f)
            pool = ChromePool(_pool_cfg)
        except Exception:
            pool = None

    @asynccontextmanager
    async def lifespan(app):
        async def expiry():
            while True:
                await asyncio.sleep(1)
                await runtime.maintain()

        if pool is not None:
            await pool.start()

        task = asyncio.create_task(expiry())
        sync_task = asyncio.create_task(_cookie_sync_background(cfg, runtime, pool=pool))
        try:
            yield
        finally:
            task.cancel()
            sync_task.cancel()
            await asyncio.gather(task, sync_task, return_exceptions=True)
            if pool is not None:
                await pool.close_all()
            await runtime.close()
            runtime.instance_lock.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/internal/warmup/{account_id}")
    async def warmup(account_id: str):
        if pool is None:
            raise HTTPException(503, detail="pool_not_configured")
        await pool.warmup_hint(account_id)
        return {"queued": True}

    def authorized(headers):
        return hmac.compare_digest(
            headers.get("authorization", ""), "Bearer " + cfg["api_key"]
        )

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if not authorized(request.headers):
            return JSONResponse({"error": "denied"}, status_code=403)
        if int(request.headers.get("content-length", "0")) > (70000 if request.url.path.endswith("/import-session") else 4096):
            return JSONResponse({"error": "too_large"}, status_code=413)
        try:
            response = await call_next(request)
        except ValueError as exc:
            busy = str(exc) == "profile_busy"
            return JSONResponse({"error": "profile_busy" if busy else "chrome_config_invalid"}, status_code=409 if busy else 422)
        except TimeoutError:
            return JSONResponse({"error": "chrome_service_timeout"}, status_code=504)
        except Exception:
            return JSONResponse({"error": "chrome_runtime_failed"}, status_code=502)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    async def health():
        return {"ready": await asyncio.to_thread(runtime.ready), "running": True,
                "browser_running": runtime.usable()}

    @app.post("/sessions")
    async def open_session(request: Request):
        async with runtime.lock:
            result = await runtime.open(await request.json())
            return {"session_id": result["session_id"]}

    @app.post("/sessions/{sid}/{action}")
    async def action(sid: str, action: str):
        async with runtime.lock:
            if not runtime.current or runtime.current["session_id"] != sid:
                if action == "close":
                    return {"ok": True}
                raise HTTPException(404)
            if action == "close":
                await runtime.close()
                return {"ok": True}
            if action == "capture":
                return await runtime.export()
            raise HTTPException(404)

    @app.post("/profiles/{profile}/import-session")
    async def import_session(profile: str, request: Request):
        from session_import import cookies_for, inject, persist
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 70000:
                raise HTTPException(413)
        data = json.loads(raw)
        token = data.pop('session_token', '')
        cookies_for(token)
        # Public import only allocates fresh dedicated profiles; never touches an
        # existing commercial/serving browser. Retried same import is fenced above.
        if not re.fullmatch(r'pb-[a-f0-9]{24}', profile):
            raise ValueError('invalid_profile')
        async with runtime.lock:
            if runtime.current and not runtime.usable():
                await runtime.close()
            if runtime.current:
                raise ValueError('profile_busy')
            options = {**data, 'profile_id': profile, 'expires_at': int(time.time())+300}
            stage = 'open'
            try:
                async with asyncio.timeout(230):
                    await runtime.open(options)
                    stage = 'inject'
                    await inject(runtime.current['cdp_port'], token)
                    stage = 'persist'
                    await persist(runtime.current['cdp_port'])
                    # Wait for Chrome to flush the profile before terminating helpers.
                    for proc in runtime.processes:
                        if proc.poll() is None and 'chrome' in str(proc.args[0]):
                            await asyncio.wait_for(asyncio.to_thread(proc.wait), 10)
                    await runtime.close()
                    stage = 'reopen'
                    await runtime.open(options)
                    stage = 'capture'
                    return await runtime.export()
            except Exception:
                return JSONResponse({'error': 'import_' + stage + '_failed'}, status_code=502)
            finally:
                await runtime.close()

    @app.post("/profiles/{profile}/discard")
    async def discard_profile(profile: str):
        if not re.fullmatch(r'pb-[a-f0-9]{24}', profile):
            raise ValueError('invalid_profile')
        async with runtime.lock:
            if runtime.current:
                raise ValueError('profile_busy')
            path = runtime.root / profile
            if path.is_symlink():
                raise ValueError('invalid_profile')
            if path.exists():
                await asyncio.to_thread(shutil.rmtree, path)
            return {'ok': True}

    @app.post("/profiles/{profile}/capture")
    async def refresh(profile: str, request: Request):
        with phase('runtime.lock_wait'):
            await runtime.lock.acquire()
        try:
            if runtime.current and not runtime.usable():
                await runtime.close()
            if runtime.current:
                raise ValueError('profile_busy')
            data = await request.json()
            try:
                with phase('runtime.open'):
                    await runtime.open(
                        {
                            **data,
                            "profile_id": profile,
                            "request_id": secrets.token_hex(16),
                            "expires_at": int(time.time()) + 120,
                        }
                    )
                return await runtime.export()
            finally:
                with phase('runtime.cleanup'):
                    await runtime.close()
        finally:
            runtime.lock.release()

    @app.get("/assets/{path:path}")
    async def asset(path: str):
        root = Path(cfg.get("novnc_dir", "/opt/chatshare-novnc")).resolve()
        file = (root / path).resolve()
        if (
            not re.fullmatch(r"(core|vendor)/[A-Za-z0-9_./-]+\.js", path)
            or not file.is_relative_to(root)
            or not file.is_file()
        ):
            raise HTTPException(404)
        return FileResponse(file, media_type="text/javascript")

    @app.websocket("/sessions/{sid}/vnc")
    async def vnc(ws: WebSocket, sid: str):
        row = runtime.current
        if (
            not authorized(ws.headers)
            or not row
            or row["session_id"] != sid
            or row["capturing"]
            or row["expires_at"] <= time.time()
            or runtime.clients
        ):
            await ws.close(code=1008)
            return
        runtime.clients.add(ws)
        await ws.accept()
        try:
            from websockets.asyncio.client import connect

            async with connect(
                f"ws://127.0.0.1:{row['ws_port']}", subprotocols=["binary"], proxy=None
            ) as upstream:

                async def up():
                    while True:
                        await upstream.send(await ws.receive_bytes())

                async def down():
                    async for message in upstream:
                        await ws.send_bytes(message)

                tasks = [asyncio.create_task(f()) for f in (up, down)]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except Exception:
            pass
        finally:
            runtime.clients.discard(ws)
            with contextlib.suppress(Exception):
                await ws.close()

    return app


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--safe-diagnostics", action="store_true",
                        help="fixed JSON only to original stderr; suppress raw stderr")
    args = parser.parse_args()
    if not args.apply:
        print(
            "dry-run: private Linux Chrome runtime; no secrets read or processes started"
        )
    else:
        if args.safe_diagnostics:
            enable_safe_diagnostics()
        import uvicorn

        cfg = load_config(args.config)
        uvicorn.run(
            create_app(cfg),
            host="127.0.0.1",
            port=int(cfg.get("port", 8793)),
            access_log=False,
            log_level="critical",
        )
