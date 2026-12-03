#!/usr/bin/env python3
"""cs — ChatShare self-proving tool.

Commands:
  up      Start the full stack with a fake upstream
  check   Run a smoke test against the running stack
  down    Stop the stack (not needed; Ctrl-C on 'up' suffices)
"""
import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'carpool'))
sys.path.insert(0, str(ROOT / 'site'))
sys.path.insert(0, str(ROOT / 'mirror'))

import os

os.environ.setdefault('PYTHON_DOTENV_DISABLED', '1')

STATE_FILE = Path('/tmp/cs-stack-state.json')


async def cmd_up(args):
    """Start fake upstream + mirror + commercial site + public site, write ports to STATE_FILE."""
    import tempfile
    from dataclasses import replace

    import uvicorn
    from mirror.accounts import StaticAccounts, single_account
    from mirror.app import create_app as mirror_create_app
    from mirror.config import Settings
    from mirror.pool import Pool

    from tests.fake_upstream import FakeUpstream

    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin,
        proxy=None,
        cookies={"__Secure-next-auth.session-token": "session-token-from-our-bundle"},
        user_agent="cs/1.0",
        originator="chatgpt.com",
        access_token="test-token",
        account_id="test-account",
        plan_type="free",
        sandbox_origin=upstream.origin,
    )
    account = replace(single_account(settings), account_id="test-account")
    pool = Pool(settings, StaticAccounts([account]))
    mirror_app = mirror_create_app(pool)

    tmp = tempfile.mkdtemp(prefix='cs-state-')

    from chatshare_site.web import create_app as site_create_app

    class _NoOpMirror:
        async def capacity(self, *a):
            return {'available_seats': 1, 'total_seats': 1}
        async def reserve(self, *a):
            return {'reservation_id': 'r', 'reserved_until': 9999999999}
        async def activate(self, *a):
            return {'grant_id': 'g', 'tier': 'plus', 'pool_policy': 'shared_5',
                    'expires_at': 9999999999, 'retain_until': 9999999999}
        async def close(self):
            pass

    class _NoOpMailer:
        async def send_code(self, email, code, purpose):
            pass

    commercial_settings = dict(
        database_path=str(Path(tmp) / 'business.sqlite3'),
        base_url='http://127.0.0.1',
        session_secret='x' * 40,
        testing=True,
        secure_cookies=False,
        epay_url='https://pay.test',
        epay_pid='pid',
        epay_key='key',
        mirror_url='http://127.0.0.1',
    )
    commercial_app = site_create_app(
        commercial_settings, mirror=_NoOpMirror(), mailer=_NoOpMailer(), clock=lambda: int(time.time())
    )

    from carpool.db import Db
    from carpool.public_web import build as public_build
    public_db = Db(Path(tmp) / 'public.sqlite3')
    public_app = public_build(
        public_db,
        origin='http://127.0.0.1',
        mirror_origin='http://127.0.0.1',
        entry_key='test-entry-key',
    )

    async def _start_server(app):
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        return server, task, port

    mirror_server, mirror_task, mirror_port = await _start_server(mirror_app)
    commercial_server, commercial_task, commercial_port = await _start_server(commercial_app)
    public_server, public_task, public_port = await _start_server(public_app)

    state = {
        'upstream': upstream.origin,
        'mirror': f'http://127.0.0.1:{mirror_port}',
        'commercial': f'http://127.0.0.1:{commercial_port}',
        'public': f'http://127.0.0.1:{public_port}',
    }
    STATE_FILE.write_text(json.dumps(state))

    print(f"upstream:   {upstream.origin}")
    print(f"mirror:     http://127.0.0.1:{mirror_port}")
    print(f"commercial: http://127.0.0.1:{commercial_port}")
    print(f"public:     http://127.0.0.1:{public_port}")
    print(f"state:      {STATE_FILE}")
    print("Press Ctrl+C to stop")

    try:
        await asyncio.gather(mirror_task, commercial_task, public_task)
    except KeyboardInterrupt:
        pass
    finally:
        for srv in (mirror_server, commercial_server, public_server):
            srv.should_exit = True
        await asyncio.gather(mirror_task, commercial_task, public_task, return_exceptions=True)
        await pool.aclose()
        await upstream.stop()
        STATE_FILE.unlink(missing_ok=True)


async def cmd_check(args):
    """Run HTTP smoke tests against the running stack. Requires 'cs up' to be running."""
    import httpx

    if not STATE_FILE.exists():
        print("ERROR: stack not running — start it with 'cs up' first", file=sys.stderr)
        sys.exit(1)

    state = json.loads(STATE_FILE.read_text())
    mirror_base = state['mirror']
    commercial_base = state['commercial']
    public_base = state['public']

    target = getattr(args, 'target', None)

    checks_def = []

    if target in (None, 'commercial'):
        checks_def += [
            ('commercial /healthz',          'GET',  commercial_base + '/healthz',         None, 200, None),
            ('commercial POST /api/auth/code','POST', commercial_base + '/api/auth/code',
             {'email': 'probe@example.test', 'purpose': 'register'}, 200, None),
            ('commercial GET /api/products',  'GET',  commercial_base + '/api/products',    None, 200, 'products'),
        ]

    if target in (None, 'public'):
        checks_def += [
            ('public /healthz',   'GET', public_base + '/healthz',   None, 200, None),
            ('public /capacity',  'GET', public_base + '/capacity',  None, 200, None),
            ('public / HTML',     'GET', public_base + '/',           None, 200, 'html'),
        ]

    if target in (None, 'mirror'):
        checks_def += [
            ('mirror /__chatshare/health', 'GET', mirror_base + '/__chatshare/health', None, 200, None),
        ]

    out_dir: Path | None = None
    if args.out:
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)

    results = []
    t_start = time.monotonic()
    ts_now = int(time.time())

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        for name, method, url, payload, expected_status, body_check in checks_def:
            t0 = time.monotonic()
            ok = False
            status = 0
            detail = ''
            try:
                if method == 'GET':
                    resp = await client.get(url)
                else:
                    csrf_resp = await client.get(commercial_base + '/api/session')
                    csrf = csrf_resp.json().get('csrf_token', '') if csrf_resp.status_code == 200 else ''
                    resp = await client.post(url, json=payload,
                                            headers={'x-csrf-token': csrf})
                status = resp.status_code
                ms = int((time.monotonic() - t0) * 1000)

                if status != expected_status:
                    detail = f'expected {expected_status}, got {status}'
                elif body_check == 'products':
                    data = resp.json()
                    if not data.get('products'):
                        detail = 'products list empty'
                    else:
                        ok = True
                elif body_check == 'html':
                    if 'html' not in resp.headers.get('content-type', '').lower():
                        detail = 'not HTML'
                    else:
                        ok = True
                else:
                    ok = True

            except Exception as exc:
                ms = int((time.monotonic() - t0) * 1000)
                detail = str(exc)

            label = 'PASS' if ok else 'FAIL'
            print(f"{label}  {name:40s}  {status}  {ms}ms" + (f"  [{detail}]" if detail else ''))
            results.append({'name': name, 'ok': ok, 'status': status, 'ms': ms, 'ts': ts_now,
                            'detail': detail})

    passed = sum(1 for r in results if r['ok'])
    failed = len(results) - passed
    duration_ms = int((time.monotonic() - t_start) * 1000)

    print(f"\n{passed}/{len(results)} passed  ({duration_ms}ms total)")

    if out_dir:
        with (out_dir / 'checks.jsonl').open('w') as f:
            for r in results:
                f.write(json.dumps(r) + '\n')
        summary = {'passed': passed, 'failed': failed, 'ts': ts_now, 'duration_ms': duration_ms}
        (out_dir / 'summary.json').write_text(json.dumps(summary, indent=2))
        print(f"evidence: {out_dir}")

    sys.exit(0 if failed == 0 else 1)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='command', required=True)

    sub.add_parser('up', help='Start the stack')

    check_p = sub.add_parser('check', help='Smoke-test the running stack')
    check_p.add_argument('--target', choices=['commercial', 'public', 'mirror'],
                         help='Limit to one target (default: all)')
    check_p.add_argument('--out', metavar='DIR',
                         help='Write checks.jsonl and summary.json to DIR')

    args = p.parse_args()

    if args.command == 'up':
        asyncio.run(cmd_up(args))
    elif args.command == 'check':
        asyncio.run(cmd_check(args))


if __name__ == '__main__':
    main()
