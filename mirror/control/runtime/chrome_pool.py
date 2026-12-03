"""Chrome process pool: N headless Chrome processes on the host, managed by LRU."""

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

try:
    import cookie_sync  # same flat directory as service.py
except ImportError:  # pragma: no cover
    cookie_sync = None  # type: ignore[assignment]

try:
    import relay_manager as _relay_manager  # same flat directory
except ImportError:  # pragma: no cover
    _relay_manager = None  # type: ignore[assignment]

log = logging.getLogger("mirror.control.runtime.chrome_pool")

_CHECKPOINT_FRESH_SECS = 6 * 3600
_CDP_TIMEOUT = 30
_CDP_POLL_INTERVAL = 0.5
_CDP_PROBE_TIMEOUT = 8
_XVFB_DISPLAY = ":99"

# Chrome slot 四级活跃度
# L0: process alive + CDP 响应 → 直接返回 cdp_port
# L1: process alive 但 CDP 无响应 → respawn（原 L0 失败路径）
# L2: 无进程，checkpoint 新鲜（< _CHECKPOINT_FRESH_SECS）→ 后台热身，立即返回 None
# L3: 无进程，checkpoint 陈旧/缺失 → 同步全启动（约 12s），返回 port 或 None
_WARMUP_BACKOFF_SECS = 600   # 刚被 LRU 踢掉的号，600s 内不优先选


@dataclass
class ChromeSlot:
    account_id: str
    cdp_port: int
    proxy: str
    profile_dir: Path
    process: subprocess.Popen | None = None
    relay_process: subprocess.Popen | None = None
    last_active: float = field(default_factory=time.time)
    warmup_task: asyncio.Task | None = None
    last_evicted: float = 0.0


class ChromePool:
    def __init__(self, config: dict):
        self._cfg = config
        self._profiles_dir = Path(config["profiles_dir"])
        self._state_dir = config["state_dir"]
        self._chrome_bin = config.get("chrome_bin", "/usr/bin/google-chrome")
        self._chrome_flags: list[str] = config.get("chrome_flags", [])
        self._cdp_base_port = int(config.get("cdp_base_port", 9300))
        self._max_active = int(config.get("max_active", 20))
        self._warm_ttl = int(config.get("warm_ttl", 7200))
        self._accounts: dict = config.get("accounts", {})
        self._slots: dict[str, ChromeSlot] = {}
        self._lock = asyncio.Lock()
        self._xvfb: subprocess.Popen | None = None
        self._port_counter = self._cdp_base_port
        self._profiles_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _spawn(self, args: list, env: dict | None = None) -> subprocess.Popen:
        """Launch a subprocess, keeping stdout/stderr silent."""
        proc = subprocess.Popen(
            args,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return proc

    async def start(self):
        """Start shared Xvfb display. Called once at pool startup."""
        if self._xvfb is None or self._xvfb.poll() is not None:
            self._xvfb = self._spawn(
                ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1440x1000x24", "-nolisten", "tcp"],
            )
            await asyncio.sleep(0.5)

    async def close_all(self):
        """Terminate all Chrome processes and Xvfb."""
        async with self._lock:
            for slot in list(self._slots.values()):
                await self._stop_chrome(slot, final_sync=False)
        if self._xvfb and self._xvfb.poll() is None:
            self._xvfb.terminate()
            try:
                await asyncio.wait_for(asyncio.to_thread(self._xvfb.wait), 5)
            except TimeoutError:
                self._xvfb.kill()
                await asyncio.to_thread(self._xvfb.wait)
        self._xvfb = None

    async def ensure_warm(self, account_id: str) -> int | None:
        """Return CDP port if Chrome is ready, else schedule warmup and return None.

        L0: process alive + CDP responds -> update last_active, return port.
        L2: no process but checkpoint fresh (<6h) -> fire warmup task, return None immediately.
        L3: no process, checkpoint stale/absent -> await full warmup (~12s), return port.
        """
        async with self._lock:
            slot = self._get_or_create_slot(account_id)

            if slot.process is not None and slot.process.poll() is None:
                port = await asyncio.to_thread(self._probe_cdp, slot.cdp_port)
                if port:
                    slot.last_active = time.time()
                    return slot.cdp_port
                log.warning("chrome_pool: CDP probe failed for account %s, respawning", account_id)
                await self._stop_chrome(slot, final_sync=False)

            # L2: no process, checkpoint fresh → fire background warmup, return None
            if self.checkpoint_fresh(account_id):
                if slot.warmup_task is None or slot.warmup_task.done():
                    slot.warmup_task = asyncio.create_task(self._warmup_bg(account_id))
                return None

            # L3: no process, checkpoint stale/absent → synchronous full startup (~12s)
            success = await self._start_chrome(slot)
            if success:
                slot.last_active = time.time()
                return slot.cdp_port
            return None

    async def warmup_hint(self, account_id: str):
        """Fire-and-forget warmup signal; safe to call without holding the lock."""
        async with self._lock:
            slot = self._get_or_create_slot(account_id)
            if slot.process is not None and slot.process.poll() is None:
                return
            if slot.warmup_task is None or slot.warmup_task.done():
                slot.warmup_task = asyncio.create_task(self._warmup_bg(account_id))

    def active_accounts(self) -> list[dict]:
        """Return info dicts for all slots with a live Chrome process."""
        result = []
        for account_id, slot in self._slots.items():
            if slot.process is None or slot.process.poll() is not None:
                continue
            acc = self._accounts.get(account_id, {})
            result.append({
                "account_id": account_id,
                "version": acc.get("version", 0),
                "origin": acc.get("origin", "https://chatgpt.com/"),
                "cdp_port": slot.cdp_port,
                "expected_chrome_major": acc.get("chrome_major", 150),
                "timezone": acc.get("timezone", "UTC"),
            })
        return result

    def checkpoint_fresh(self, account_id: str) -> bool:
        acc = self._accounts.get(account_id, {})
        path = self._checkpoint_path(
            account_id,
            acc.get("version", 0),
            acc.get("origin", "https://chatgpt.com/"),
        )
        if not path.exists():
            return False
        try:
            return time.time() - path.stat().st_mtime < _CHECKPOINT_FRESH_SECS
        except OSError:
            return False

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_or_create_slot(self, account_id: str) -> ChromeSlot:
        if account_id not in self._slots:
            port = self._next_port()
            acc = self._accounts.get(account_id, {})
            self._slots[account_id] = ChromeSlot(
                account_id=account_id,
                cdp_port=port,
                proxy=acc.get("proxy", ""),
                profile_dir=self._profiles_dir / account_id,
            )
        return self._slots[account_id]

    def _next_port(self) -> int:
        port = self._port_counter
        self._port_counter += 1
        return port

    async def _warmup_bg(self, account_id: str):
        async with self._lock:
            slot = self._get_or_create_slot(account_id)
            if slot.process is not None and slot.process.poll() is None:
                return
            await self._start_chrome(slot)

    def _start_relay(self, slot: ChromeSlot) -> int | None:
        """Start a local no-auth SOCKS5 relay for an authenticated proxy.

        Chrome 150 rejects socks5://user:pass@host — the relay strips auth at
        the system level so Chrome only sees socks5://127.0.0.1:<local_port>.
        Returns the local port, or None on failure.
        """
        import re as _re
        import socket as _socket
        m = _re.match(r'socks5h?://([^:]+):([^@]+)@([^:]+):(\d+)', slot.proxy)
        if not m:
            return None
        user, password, up_host, up_port = m.group(1), m.group(2), m.group(3), int(m.group(4))
        with _socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            local_port = s.getsockname()[1]
        if _relay_manager is not None:
            proc = _relay_manager.start(local_port, up_host, up_port, user, password)
            if _relay_manager.wait_ready(proc, local_port):
                slot.relay_process = proc
                return local_port
            log.warning("chrome_pool: relay exited early for account %s", slot.account_id)
            return None
        relay_script = Path(__file__).with_name('socks5_relay.py')
        if not relay_script.exists():
            log.warning("chrome_pool: socks5_relay.py not found at %s", relay_script)
            return None
        proc = self._spawn([
            'python3', str(relay_script),
            str(local_port), up_host, str(up_port), user, password,
        ])
        for _ in range(20):
            time.sleep(0.1)
            if proc.poll() is not None:
                log.warning("chrome_pool: relay exited early for account %s", slot.account_id)
                return None
            try:
                import socket as _socket2
                with _socket2.create_connection(('127.0.0.1', local_port), timeout=0.2):
                    slot.relay_process = proc
                    return local_port
            except OSError:
                continue
        proc.terminate()
        return None

    async def _start_chrome(self, slot: ChromeSlot) -> bool:
        """Start a Chrome process for the given slot. Must be called under self._lock.

        Returns True if CDP is ready within _CDP_TIMEOUT seconds.
        Evicts the LRU slot first if active count >= max_active.
        """
        active = [s for s in self._slots.values()
                  if s.process is not None and s.process.poll() is None]

        if len(active) >= self._max_active:
            within_ttl = [s for s in active if time.time() - s.last_active < self._warm_ttl]
            if len(within_ttl) >= self._max_active:
                log.warning(
                    "chrome_pool: all %d active slots within warm_ttl, refusing new start for %s",
                    self._max_active,
                    slot.account_id,
                )
                return False
            lru = min(active, key=lambda s: s.last_active)
            lru.last_evicted = time.time()
            await self._stop_chrome(lru, final_sync=True)

        slot.profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        proxy_arg = slot.proxy
        if proxy_arg and "@" in proxy_arg:
            relay_port = await asyncio.to_thread(self._start_relay, slot)
            if relay_port:
                proxy_arg = f"socks5://127.0.0.1:{relay_port}"
            else:
                log.warning(
                    "chrome_pool: relay start failed for account %s, skipping proxy",
                    slot.account_id,
                )
                proxy_arg = ""

        args = [
            self._chrome_bin,
            "--user-data-dir=" + str(slot.profile_dir),
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=" + str(slot.cdp_port),
            "--no-sandbox",
            "--disable-gpu",
            "--no-first-run",
            "--disable-sync",
        ]
        if proxy_arg:
            args.append("--proxy-server=" + proxy_arg)
        args.extend(self._chrome_flags)

        env = {**os.environ, "DISPLAY": _XVFB_DISPLAY}

        slot.process = self._spawn(args, env)

        deadline = time.monotonic() + _CDP_TIMEOUT
        while time.monotonic() < deadline:
            if slot.process.poll() is not None:
                log.warning("chrome_pool: Chrome exited early for account %s", slot.account_id)
                slot.process = None
                return False
            port = await asyncio.to_thread(self._probe_cdp, slot.cdp_port)
            if port:
                return True
            await asyncio.sleep(_CDP_POLL_INTERVAL)

        log.warning("chrome_pool: CDP timeout for account %s", slot.account_id)
        await self._stop_chrome(slot, final_sync=False)
        return False

    async def _stop_chrome(self, slot: ChromeSlot, *, final_sync: bool):
        proc_alive = slot.process is not None and slot.process.poll() is None
        if final_sync and cookie_sync is not None and proc_alive:
            acc = self._accounts.get(slot.account_id, {})
            try:
                await cookie_sync.sync_one(
                    account_id=slot.account_id,
                    version=acc.get("version", 0),
                    origin=acc.get("origin", "https://chatgpt.com/"),
                    cdp_port=slot.cdp_port,
                    expected_chrome_major=acc.get("chrome_major", 150),
                    timezone=acc.get("timezone", "UTC"),
                    state_dir=self._state_dir,
                )
            except Exception:
                pass

        if slot.warmup_task and not slot.warmup_task.done():
            slot.warmup_task.cancel()
            slot.warmup_task = None

        proc = slot.process
        slot.process = None
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(asyncio.to_thread(proc.wait), 10)
                except TimeoutError:
                    proc.kill()
                    await asyncio.to_thread(proc.wait)

        relay = slot.relay_process
        slot.relay_process = None
        if relay is not None and relay.poll() is None:
            relay.terminate()

    def _probe_cdp(self, port: int) -> bool:
        """HTTP GET /json/version; returns True if Chrome responds. Runs in a thread."""
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version",
                timeout=_CDP_PROBE_TIMEOUT,
            ) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _checkpoint_path(self, account_id: str, version, origin: str) -> Path:
        identity = {"account_id": account_id, "version": version, "origin": origin}
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        return Path(self._state_dir) / "cookie-checkpoints" / (key + ".json")
