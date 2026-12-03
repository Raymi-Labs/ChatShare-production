"""Execute exactly one audited new-empty-slot operation in its owning pool."""
import argparse
import re

from mirror_control import chrome_worker, clock
from mirror_control.db import Db
from mirror_control.public_slot_worker import claim_create_on


def main():
    from worker import load_config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation')
    args = parser.parse_args()
    if not re.fullmatch(r'[a-f0-9]{32}', args.operation):
        parser.error('expected slot operation id')
    config = load_config()
    if not config.get('slot_controller'):
        raise SystemExit('slot_controller_not_configured')
    db = Db(config['db'])
    try:
        job = db.write_now(lambda c: claim_create_on(c, args.operation, clock.now()))
        if not job:
            raise SystemExit('slot_job_not_available')
        chrome_worker.execute(db, config, job)
        result = db.read_now(lambda c: c.execute(
            'SELECT state,error FROM public_slot_operations WHERE id=?',
            (args.operation,)).fetchone())
        print(result['state'], result['error'])
        return 0 if result['state'] == 'done' else 1
    finally:
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
