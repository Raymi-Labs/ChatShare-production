"""Switch only the three-hour report entry point, from an exact on-host release."""
import argparse
import os
from pathlib import Path
import re
import subprocess

HOME = Path('/opt/chatshare-bot')
SERVICE = 'chatshare-three-hour-report.service'
TIMER = 'chatshare-three-hour-report.timer'
DROP_IN = Path('/etc/systemd/system') / (SERVICE + '.d') / '80-live-pool.conf'


def system(*args):
    return subprocess.check_output(['systemctl', *args], text=True).strip()


def start_line(path):
    if not re.fullmatch(r'/opt/chatshare-bot/releases/[a-f0-9]{40}/tools/ops_bot/live_pool_patrol\.py', str(path)):
        raise ValueError('invalid_release_path')
    return f'ExecStart=/usr/bin/python3 -B {path} --send'


def contents(path):
    return '[Service]\nExecStart=\n'+start_line(path)+'\nTimeoutStartSec=30min\n'


def verify(source):
    subprocess.run(['systemd-analyze','verify',SERVICE,TIMER], check=True)
    if system('is-active',TIMER) != 'active':
        raise RuntimeError('timer_not_active')
    start = system('show',SERVICE,'-p','ExecStart','--value')
    if str(source) not in start.split():
        raise RuntimeError('wrong_service_entrypoint')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('apply','rollback'))
    parser.add_argument('revision')
    args = parser.parse_args()
    if os.geteuid()!=0 or not re.fullmatch('[a-f0-9]{40}',args.revision):
        parser.error('root and exact SHA required')
    scripts = HOME/'releases'/args.revision/'tools/ops_bot'
    new = scripts/'live_pool_patrol.py'
    if Path(__file__).resolve() != scripts/Path(__file__).name or not new.is_file():
        parser.error('wrong release directory')
    if system('show',SERVICE,'-p','ActiveState','--value') not in ('inactive','failed'):
        parser.error('report is running')
    body = contents(new)
    if args.action == 'rollback':
        if DROP_IN.is_symlink() or not DROP_IN.is_file() or DROP_IN.read_text()!=body:
            parser.error('drop-in does not match this release')
        DROP_IN.unlink()
        system('daemon-reload')
        print('original three-hour report restored; timers unchanged')
        return 0
    start = system('show',SERVICE,'-p','ExecStart','--value')
    match = re.search(r'(/opt/chatshare-bot/releases/[a-f0-9]{40}/tools/ops_bot/ops_reports_v2\.py) patrol --send',start)
    if not match or os.path.lexists(DROP_IN):
        parser.error('unexpected previous entry point; refusing to switch')
    previous = Path(match[1])
    verify(previous)
    DROP_IN.parent.mkdir(exist_ok=True)
    with DROP_IN.open('x') as file:
        file.write(body)
    try:
        DROP_IN.chmod(0o644)
        system('daemon-reload')
        verify(new)
    except BaseException:
        DROP_IN.unlink()
        system('daemon-reload')
        verify(previous)
        raise
    print('three-hour report entry point switched; timers unchanged')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
