"""Exclusive whole-pool scheduler ownership for foreground service commands.

Both runtimes MUST mount the same host directory and use the same lock file.
Never unlink that file or place it on separate container overlays. This guard
cannot fence legacy processes that were not launched through it; stop and verify
those processes before the first handoff. It never stops a service itself.

Example (only after approved cutover):
python -m mirror_control.public_pool_guard --lock /pool-authority/scheduler.lock \
  --owner public -- uvicorn mirror_control.web:application --factory
"""
import argparse
import fcntl
import json
import os
import sys


class PoolBusy(RuntimeError):
    pass


class PoolGuard:
    def __init__(self, path, owner):
        if owner not in ('mirror', 'commercial', 'public'):
            raise ValueError('Unknown pool owner')
        self.path, self.owner, self.fd = path, owner, None

    def acquire(self):
        if self.fd is not None:
            raise ValueError('Guard already acquired')
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PoolBusy('Another runtime owns the scheduler pool') from None
            os.ftruncate(fd, 0)
            os.write(fd, json.dumps({'owner': self.owner, 'pid': os.getpid()}).encode())
            os.fsync(fd)
            self.fd = fd
        except BaseException:
            os.close(fd)
            raise

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def execute(self, command):
        if self.fd is None or not command:
            raise ValueError('Acquire the pool and provide a foreground command first')
        # exec keeps this PID and lock for the entire service lifetime, even if
        # the launcher would otherwise be killed between starting and waiting.
        os.set_inheritable(self.fd, True)
        os.environ['CHATSHARE_POOL_LOCK_FD'] = str(self.fd)
        os.execvp(command[0], command)


def inherited_fds():
    """Pass the same open lock description into every scheduler subprocess."""
    value = os.environ.get('CHATSHARE_POOL_LOCK_FD')
    if value is None:
        return ()
    fd = int(value)
    os.fstat(fd)  # A stale environment value must fail closed.
    return (fd,)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lock', required=True)
    parser.add_argument('--owner', required=True, choices=('mirror', 'commercial', 'public'))
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command:
        parser.error('Provide a foreground service command after --')
    guard = PoolGuard(args.lock, args.owner)
    try:
        guard.acquire()
        guard.execute(command)
    except PoolBusy:
        print('Scheduler pool is already owned; service was not started', file=sys.stderr)
        return 75
    finally:
        guard.close()


if __name__ == '__main__':
    sys.exit(main())
