"""Run API and optional slot worker with one inherited whole-pool lock."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .public_pool_guard import PoolGuard, inherited_fds


def main():
    guard=PoolGuard(os.environ['MIRROR_POOL_LOCK'],'mirror')
    guard.acquire()
    os.set_inheritable(guard.fd,True)
    os.environ['CHATSHARE_POOL_LOCK_FD']=str(guard.fd)
    children=[]
    stopping=False
    def stop(*args):
        nonlocal stopping
        stopping=True
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    try:
        commands=[[sys.executable,'-m','uvicorn','mirror_control.web:application','--factory','--host',os.environ.get('MIRROR_CONTROL_HOST','127.0.0.1'),'--port',os.environ.get('MIRROR_CONTROL_PORT','8910')]]
        if os.environ.get('SLOT_WORKER_CONFIG'):
            commands.append([sys.executable,str(Path(__file__).resolve().parents[1]/'worker/loop.py')])
        for command in commands:
            children.append(subprocess.Popen(command,pass_fds=inherited_fds()))
        while not stopping:
            for child in children:
                if child.poll() is not None:
                    raise SystemExit(child.returncode or 1)
            time.sleep(.5)
    finally:
        for child in children:
            if child.poll() is None:child.terminate()
        for child in children:
            try:child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill();child.wait()
        guard.close()


if __name__=='__main__':main()
