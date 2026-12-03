"""Observe only configured production slots; never operate VM lifecycle or exports."""
import json
import time

from mirror_control import chrome_worker
from mirror_control.db import Db


def main():
    with open('/run/private/worker.json') as handle:
        config = json.load(handle)
    if config.get('slot_controller') or not config.get('slot_routes'):
        raise ValueError('Explicit observation-only slot allowlist required')
    db = Db(config['db'])
    try:
        while True:
            try:
                chrome_worker.sync(db, config, 'all')
                print('commercial inventory observation completed', flush=True)
            except Exception:
                # Raw transport exceptions may contain private proxy addresses.
                print('commercial inventory observation failed', flush=True)
            time.sleep(300)
    finally:
        db.close()


if __name__ == '__main__':
    main()
