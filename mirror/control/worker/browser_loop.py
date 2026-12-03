"""Consume only Chrome jobs for this database; never schedule VM lifecycle work."""
import fcntl
import time

from mirror_control import clock
from mirror_control.db import Db
from mirror_control.slot_observability import KINDS, schedule_keepalive_on
from worker import load_config, run_host_jobs

# Schedule keepalive jobs roughly every 10 minutes of worker wall-clock time.
# The actual capture interval is controlled by KEEPALIVE_INTERVAL in
# slot_observability.py (6 hours); this just sets how often we *check* whether
# any account is due.  10 minutes is cheap (one read query) and means no
# account ever waits more than 10 minutes past its due time.
KEEPALIVE_SCHEDULE_INTERVAL = 600  # seconds


def browser_kinds(config):
    if config.get('slot_controller'):
        raise ValueError('browser_worker_must_not_have_slot_controller')
    return tuple(kind for kind in KINDS if kind.startswith('chrome.'))


def main():
    config = load_config()
    kinds = browser_kinds(config)
    last_keepalive_schedule = 0.0
    with open('/run/chatshare-browser-worker.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = Db(config['db'])
        try:
            db.migrate()
            while True:
                now = clock.now()
                if now - last_keepalive_schedule >= KEEPALIVE_SCHEDULE_INTERVAL:
                    enqueued = db.write_now(
                        lambda c: schedule_keepalive_on(c, now))
                    if enqueued:
                        print(f"keepalive: scheduled {enqueued} account(s)")
                    last_keepalive_schedule = now
                run_host_jobs(db, config, kinds)
                time.sleep(5)
        finally:
            db.close()


if __name__ == '__main__':
    main()
