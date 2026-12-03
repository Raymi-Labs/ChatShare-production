"""Probe inside the fixed owning container; proxy credentials stay in process."""
import ipaddress
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

TARGET = 'https://chatgpt.com/'
MAX_ROUTES = 12


def check(row, inspect_exit, reach_target):
    proxy, expected = row
    try:
        parsed = urlsplit(proxy)
        if (parsed.scheme != 'socks5h' or not parsed.hostname or not parsed.port
                or parsed.path or parsed.query or parsed.fragment):
            return 'unconfirmed'
    except (ValueError, TypeError):
        return 'unconfirmed'
    try:
        observed = ipaddress.ip_address(inspect_exit(proxy)['exit_ip'])
    except Exception:
        return 'exit_probe_failed'
    if expected:
        try:
            if observed != ipaddress.ip_address(expected):
                return 'exit_drift'
        except ValueError:
            return 'unconfirmed'
    try:
        code = reach_target(proxy)
    except Exception:
        return 'target_unreachable'
    # The unauthenticated endpoint can challenge or throttle a healthy network.
    # Do not treat that as loss of socket/TLS connectivity or a failed login.
    return 'target_reached' if code in (200,301,302,307,308,401,403,429) else 'target_response'


def main():
    from contextlib import closing

    from curl_cffi import requests
    if sys.argv[1:] == ['public']:
        from carpool.chrome_worker import probe_egress
        db_path = 'file:/public-state/public.sqlite3?mode=ro'
    elif sys.argv[1:] in ([], ['shared']):
        from mirror_control.chrome_worker import probe_egress
        db_path = 'file:/state/mirror.sqlite3?mode=ro'
    else:
        raise SystemExit('egress_probe_scope_unavailable')
    try:
        ids=json.loads(sys.stdin.read(8193))
        if (not isinstance(ids,list) or not ids or len(ids)>MAX_ROUTES
                or len(set(ids))!=len(ids) or not all(isinstance(x,str) and 0<len(x)<=100 for x in ids)):
            raise ValueError()
        with closing(sqlite3.connect(db_path,uri=True,timeout=4)) as db:
            db.execute('PRAGMA query_only=1')
            rows=dict((eid,(url,ip)) for eid,url,ip in db.execute(
                'SELECT egress_id,url,exit_ip FROM egress WHERE state=? AND egress_id IN ('+
                ','.join('?' for _ in ids)+')',('active',*ids)))
    except Exception:
        raise SystemExit('egress_probe_input_unavailable') from None
    def reach(proxy):
        return requests.head(TARGET,proxy=proxy,timeout=8,allow_redirects=False).status_code
    def probe(eid):
        return eid,check(rows[eid],probe_egress,reach) if eid in rows else 'unconfirmed'
    with ThreadPoolExecutor(max_workers=min(4,len(ids))) as pool:
        print(json.dumps(dict(pool.map(probe,ids))))


if __name__ == '__main__':
    main()
