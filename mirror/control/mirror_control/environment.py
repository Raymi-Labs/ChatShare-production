"""Provision an empty, dedicated mirror control state directory."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

from .db import Db

MARKER = 'mirror-environment.json'


def _identity(origin, mirror_origin):
    for value in (origin, mirror_origin):
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError('Public origins must be HTTPS origins without credentials or paths')
    return dict(version=1, purpose='mirror-core', database='mirror.sqlite3',
                public_origin=origin, mirror_origin=mirror_origin)


def validate(root, origin, mirror_origin):
    database=Path(root)/"mirror.sqlite3"
    if not root:
        raise ValueError('MIRROR_CONTROL_STATE must identify a provisioned mirror environment')
    root = Path(root).resolve()
    expected = _identity(origin, mirror_origin)
    try:
        marker = json.loads((root / MARKER).read_text())
    except (OSError, ValueError):
        raise ValueError('Mirror environment is not provisioned') from None
    if marker != expected or Path(database).resolve() != root / expected['database']:
        raise ValueError('Mirror environment identity mismatch; refusing database access')
    return root / expected['database']


def initialize(root, origin, mirror_origin):
    identity = _identity(origin, mirror_origin)
    root = Path(root).resolve()
    if (root / MARKER).exists():
        return validate(root, origin, mirror_origin)
    if root.exists() and any(root.iterdir()):
        raise ValueError('Refusing to initialize a nonempty state directory')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Exclusive creation makes concurrent attempts fail instead of changing identity.
    with (root / MARKER).open('x') as handle:
        json.dump(identity, handle, sort_keys=True)
        handle.write('\n')
    return root / identity['database']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-root', required=True)
    parser.add_argument('--public-origin', required=True)
    parser.add_argument('--mirror-origin', required=True)
    args = parser.parse_args()
    database = initialize(args.state_root, args.public_origin, args.mirror_origin)
    Db(database).migrate()
    database.chmod(0o600)
    print(json.dumps({'state_root': str(database.parent), 'database': str(database)}))


if __name__ == '__main__':
    main()
