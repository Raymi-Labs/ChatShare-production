"""SOCKS5 relay 生命周期管理：随 worker 启动，账号退出时清理。"""
import socket
import subprocess
import time
from pathlib import Path

RELAY_SCRIPT = Path(__file__).with_name("socks5_relay.py")


def start(local_port: int, up_host: str, up_port: int,
          user: str, password: str) -> subprocess.Popen:
    """启动一个 relay 进程，返回 Popen 对象。调用方负责 terminate()。"""
    return subprocess.Popen(
        ["python3", str(RELAY_SCRIPT), str(local_port),
         up_host, str(up_port), user, password],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def wait_ready(proc: subprocess.Popen, local_port: int,
               timeout: float = 2.0) -> bool:
    """等待 relay 在 local_port 上监听，最多等 timeout 秒。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", local_port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.1)
    return False
