"""Consume only Chrome jobs for this database; never schedule VM lifecycle work."""
import fcntl
import time
from worker import load_config, run_host_jobs
from mirror_control.db import Db
from mirror_control.slot_observability import KINDS


def browser_kinds(config):
    if config.get('slot_controller'):
        raise ValueError('browser_worker_must_not_have_slot_controller')
    return tuple(kind for kind in KINDS if kind.startswith('chrome.'))


def main():
    config = load_config()
    kinds = browser_kinds(config)
    with open('/run/chatshare-browser-worker.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = Db(config['db'])
        try:
            db.migrate()
            while True:
                run_host_jobs(db, config, kinds)
                time.sleep(5)
        finally:
            db.close()


if __name__ == '__main__':
    main()
