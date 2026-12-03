"""Run fixed account probes from the owning control container."""
import asyncio
from contextlib import closing
import json
import os
import re
import sqlite3
import sys

MAX_ACCOUNTS = 4
ACCOUNT = re.compile(r'[A-Za-z0-9_-]{1,64}')


class Reader:
    async def read(self, query):
        with closing(sqlite3.connect('file:/state/mirror.sqlite3?mode=ro', uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            return query(connection)


async def main():
    import httpx
    from mirror_control import patrol_health

    values = json.loads(sys.stdin.read(4097))
    if (not isinstance(values,list) or not 0<len(values)<=MAX_ACCOUNTS
            or any(not isinstance(x,list) or len(x)!=2 or not isinstance(x[0],str)
                or not ACCOUNT.fullmatch(x[0]) or type(x[1]) is not int or x[1]<0 for x in values)
            or len({x[0] for x in values})!=len(values)):
        raise SystemExit('invalid account probe request')
    key = os.environ.get('MIRROR_INTERNAL_KEY','')
    owner_url = os.environ.get('MIRROR_HEALTH_URL','')
    if not key or not owner_url:
        raise SystemExit('account probe authentication unavailable')
    db = Reader()
    lock = asyncio.Lock()
    async with httpx.AsyncClient(base_url=owner_url, trust_env=False, timeout=40,
                                 follow_redirects=False) as client:
        responses = {}
        for aid, revision in values:
            responses[aid] = await patrol_health.observe(db, client, key, aid, revision, lock)
    print(json.dumps(responses))


if __name__ == '__main__':
    asyncio.run(main())
