"""Independent sync/browser/export lanes: slow captures cannot starve snapshots."""
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from mirror_control.public_pool_guard import inherited_fds


def main():
    processes = {}
    try:
        while True:
            for lane in ('sync', 'browser', 'export'):
                current = processes.get(lane)
                if current is None or current[0].poll() is not None:
                    if current and current[0].returncode:
                        raise SystemExit(current[0].returncode)
                    processes[lane] = (subprocess.Popen([sys.executable, str(Path(__file__).with_name('worker.py')), '--apply', '--lane', lane], pass_fds=inherited_fds()), time.monotonic())
                elif time.monotonic() - current[1] > 1900:
                    raise SystemExit('worker lane deadline exceeded')
            time.sleep(30)
    finally:
        for process, _ in processes.values():
            if process.poll() is None:
                process.terminate()
        for process, _ in processes.values():
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == '__main__':
    main()
