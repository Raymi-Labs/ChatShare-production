"""Read active slot bindings and fixed /health endpoints in the owning worker."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import re
import sqlite3
import sys

MAX_SLOTS = 16
CONFIG = '/run/private/chrome-routes.json'
SLOT_ID = re.compile(r'[A-Za-z0-9_.-]{1,100}')
OUTCOMES = frozenset(('ready','ready_idle','ready_browser_running','runtime_not_ready',
                      'route_missing','unconfirmed'))


def readiness(data):
    if not isinstance(data,dict) or any(type(data.get(k)) is not bool for k in ('ready','running')):
        return 'unconfirmed'
    if not (data['ready'] and data['running']):
        return 'runtime_not_ready'
    if type(data.get('browser_running')) is not bool:
        return 'ready'
    return 'ready_browser_running' if data['browser_running'] else 'ready_idle'


def read_runtime(route):
    import httpx

    try:
        with httpx.Client(trust_env=False,follow_redirects=False,timeout=3) as client:
            with client.stream('GET',route['base_url']+'/health',headers={
                    'Authorization':'Bearer '+route['api_key'],'Accept-Encoding':'identity'}) as response:
                if response.status_code!=200 or response.headers.get('content-encoding','identity')!='identity':
                    return 'unconfirmed'
                raw=bytearray()
                for chunk in response.iter_raw():
                    raw.extend(chunk)
                    if len(raw)>4096:
                        return 'unconfirmed'
        return readiness(json.loads(raw))
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, RecursionError):
        return 'unconfirmed'


def observe(ids, bound, catalog, route, read):
    """A missing route in a valid catalog is evidence; a failed request is not proof of downtime."""
    if not isinstance(catalog, dict):
        raise ValueError('invalid Chrome catalog')

    def check(slot):
        if slot not in bound:
            return slot,'unconfirmed'
        if slot not in catalog:
            return slot,'route_missing'
        try:
            result=read(route(slot))
            return slot,result if result in OUTCOMES else 'unconfirmed'
        except (OSError, ValueError, TypeError, KeyError):
            return slot,'unconfirmed'

    with ThreadPoolExecutor(max_workers=4) as workers:
        return dict(workers.map(check,ids))


def main():
    try:
        if sys.argv[1:] == ['shared']:
            from mirror_control import chrome_transport as transport
            path = 'file:/state/mirror.sqlite3?mode=ro'
        elif sys.argv[1:] == ['public']:
            from carpool import chrome_transport as transport
            path = 'file:/public-state/public.sqlite3?mode=ro'
        else:
            raise ValueError('invalid Chrome scope')
        ids = json.loads(sys.stdin.read(4097))
        if (not isinstance(ids,list) or not 0 < len(ids) <= MAX_SLOTS
                or not all(isinstance(s,str) and SLOT_ID.fullmatch(s) for s in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError('invalid Chrome slot list')
        with closing(sqlite3.connect(path,uri=True,timeout=4)) as c:
            c.execute('PRAGMA query_only=1')
            bound={row[0] for row in c.execute("SELECT DISTINCT slot_id FROM accounts "
                                              "WHERE status='active' AND purpose<>'off'")}
        catalog=transport.load(CONFIG).get('slots')
        result=observe(ids,bound,catalog,lambda slot:transport.route(slot,CONFIG),read_runtime)
    except (ImportError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        raise SystemExit('Chrome probe source unavailable') from None
    print(json.dumps(result))


if __name__ == '__main__':
    main()
