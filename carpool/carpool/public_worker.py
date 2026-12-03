"""Start the existing slot worker only against a provisioned public database.

Production cutover only. Do not enable this for the acceptance pool while the
commercial worker still manages the same upstream accounts.
"""
import argparse
import json
import os
import stat
import sys
from pathlib import Path

from .public_environment import MARKER, validate
from .public_pool_guard import PoolBusy, PoolGuard


def check_config(config, state_root):
    path, root = Path(config), Path(state_root).resolve()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError('Expected regular private worker configuration')
    value = json.loads(path.read_text())
    marker = json.loads((root / MARKER).read_text())
    target = validate(root, value['db'], marker['public_origin'], marker['mirror_origin'])
    if not target.is_file():
        raise ValueError('Public database must be prepared first')
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--state-root', required=True)
    parser.add_argument('--lock', required=True)
    args = parser.parse_args()
    guard = PoolGuard(args.lock, 'public')
    try:
        check_config(args.config, args.state_root)
        guard.acquire()
        os.environ['SLOT_WORKER_CONFIG'] = str(Path(args.config).resolve())
        guard.execute([sys.executable, '/app/loop.py'])
    except PoolBusy:
        parser.exit(75, 'Another scheduler owns the pool; public worker not started.\n')
    except (ValueError, KeyError, OSError):
        parser.exit(1, 'Public worker configuration or state identity rejected.\n')
    finally:
        guard.close()


if __name__ == '__main__':
    main()
