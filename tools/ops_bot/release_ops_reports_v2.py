"""On-host reversible scheduler switch; run from the exact release directory."""
import argparse
import os
from pathlib import Path
import re
import subprocess

SITE = Path('/etc/systemd/system')
HOME = Path('/opt/chatshare-bot')
PATROL = 'chatshare-three-hour-report'


def run(*command):
    subprocess.run(command, check=True)


def units(source):
    body = '[Service]\nExecStart=\nExecStart=/usr/bin/python3 -B '+str(source)
    tail = ' --send\nEnvironment=PYTHONPATH=/opt/chatshare-bot\nTimeoutStartSec=180\n'
    return {
        SITE/'chatshare-daily-report.service.d/70-ops-v2.conf': body+' daily'+tail,
        SITE/'chatshare-weekly-report.service.d/70-ops-v2.conf': body+' weekly'+tail,
        SITE/(PATROL+'.service'): '[Unit]\nDescription=ChatShare core patrol\nAfter=docker.service\n'
            +body.replace('ExecStart=\n','')+' patrol'+tail+'Type=oneshot\n',
        SITE/(PATROL+'.timer'): '[Unit]\nDescription=ChatShare core patrol every three hours\n'
            '[Timer]\nOnCalendar=*-*-* 00,03,06,09,12,15,18,21:00:00 UTC\nAccuracySec=1min\n'
            '[Install]\nWantedBy=timers.target\n',
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=('apply','rollback'))
    p.add_argument('revision')
    args = p.parse_args()
    if os.geteuid()!=0 or not re.fullmatch('[0-9a-f]{40}', args.revision):
        p.error('root and exact Git SHA required')
    release = HOME/'releases'/args.revision
    src = release/'tools/ops_bot/ops_reports_v2.py'
    if Path(__file__).resolve().parent != src.parent or not src.is_file():
        p.error('wrong release directory')
    configs = units(src)
    names = ['chatshare-daily-report.service','chatshare-weekly-report.service',PATROL+'.service']

    def rollback(owned):
        run('systemctl','disable','--now',PATROL+'.timer')
        for path in owned:
            path.unlink()
        run('systemctl','daemon-reload')

    if args.action=='rollback':
        if not all(path.is_file() and path.read_text()==body for path,body in configs.items()):
            p.error('active configs do not match this release')
        rollback(configs)
        print('original daily/weekly restored; patrol timer disabled')
        return
    if any(os.path.lexists(path) for path in configs):
        p.error('scheduler already configured; refusing to overwrite')
    for name in names[:2]:
        status = subprocess.check_output(['systemctl','show',name,'-p','ActiveState','--value'],text=True)
        if status.strip() not in ('inactive','failed'):
            p.error('a report is running')
    written = []
    try:
        for path, body in configs.items():
            path.parent.mkdir(parents=True,exist_ok=True)
            with path.open('x') as f:
                written.append(path)
                f.write(body)
            path.chmod(0o644)
        run('systemctl','daemon-reload')
        run('systemd-analyze','verify',*names,PATROL+'.timer')
        run('systemctl','enable','--now',PATROL+'.timer')
        for name in ('chatshare-daily-report.timer','chatshare-weekly-report.timer',PATROL+'.timer'):
            run('systemctl','is-active',name)
    except BaseException:
        subprocess.run(['systemctl','disable','--now',PATROL+'.timer'],capture_output=True)
        for path in written:
            path.unlink(missing_ok=True)
        run('systemctl','daemon-reload')
        raise
    print('active',args.revision)


if __name__=='__main__':
    main()
