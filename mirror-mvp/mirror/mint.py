"""Mint a seat pass on the server, for the operator.

The owner seat used to be what any browser without a cookie got. It is now a
seat like the others: reachable only with a signed pass. Passengers get theirs
from `/enter`. The owner's will come the same way, from a ticket the carpool
admin issues, and until that admin exists this is the only way to get one.

    docker exec mirror-mvp python -m mirror.mint <account> owner 600

**The account is not optional any more.** A seat number is scoped to an
account, and a pass that named only a seat could not be honoured — every account
has its own `seat-1`. Pass the upstream account id, the same `dd4588db-…` that
appears in the pool.

Prints the pass alone on stdout, so it can be piped straight into a request:

    PASS=$(docker exec mirror-mvp python -m mirror.mint "$ACCOUNT" owner 600)
    curl -s -H "Cookie: __chatshare_seat=$PASS" https://chat.chatshare.tv/ | ...

**It is a credential.** An owner pass reads every conversation on the account.
Never echo it into a terminal log, a ticket or a chat. Keep the lifetime short.
The default is ten minutes.

It signs with the same key the running app does (`MIRROR_CARPOOL_KEY`), so it
must run inside the container. On a laptop with no key it signs with a key that
dies with this process, and the result is useless, which is the right failure.
"""
from __future__ import annotations

import os
import sys
import time

from .seats import issue_pass, pass_key, valid_account, valid_seat


USAGE = "usage: python -m mirror.mint <account> <seat> [seconds]"


def main(argv: list[str]) -> int:
    if len(argv) < 2 or valid_account(argv[0]) is None or valid_seat(argv[1]) is None:
        print(USAGE, file=sys.stderr)
        return 2
    seconds = int(argv[2]) if len(argv) > 2 else 600
    key = pass_key(os.environ.get("MIRROR_CARPOOL_KEY") or "")
    value, _ = issue_pass(key, argv[0], argv[1], time.time() + seconds)
    print(value)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
