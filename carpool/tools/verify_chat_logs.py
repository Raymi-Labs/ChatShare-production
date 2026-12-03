"""Read-only production log check for a verify_chat_turns.py result.

Usage: python3 carpool/tools/verify_chat_logs.py BROWSER_RESULT.json OUTPUT.json
Only status counts are emitted; raw access logs and credentials never leave memory.
"""
import collections
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path

evidence = json.loads(Path(sys.argv[1]).read_text())
start, end = evidence['started_utc'], evidence['finished_utc']
begin = dt.datetime.fromisoformat(start.replace('Z', '+00:00'))
finish = dt.datetime.fromisoformat(end.replace('Z', '+00:00'))
start = begin.strftime('%Y-%m-%dT%H:%M:%SZ')
finish += dt.timedelta(seconds=2)
end = finish.strftime('%Y-%m-%dT%H:%M:%SZ')
report = {'since': start, 'until': end}
for name, key, host, command in [
    ('mirror', '/Users/Zhuanz/.ssh/chatshare_deploy', 'ubuntu@15.204.47.100',
     f'sudo docker logs --since {start} --until {end} commercial-production-mirror 2>&1'),
    ('ovh_nginx', '/Users/Zhuanz/.ssh/chatshare_deploy', 'ubuntu@15.204.47.100',
     'sudo tail -n 10000 /var/log/nginx/access.log'),
    ('jump_nginx', '/tmp/jumpkey', 'root@155.103.118.155',
     'tail -n 10000 /var/log/nginx/chatshare.access.log /var/log/nginx/chatshare-edge.access.log'),
]:
    try:
        p = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=12',
                            '-i', key, host, command], capture_output=True, text=True, timeout=25)
    except subprocess.TimeoutExpired:
        report[name] = {'timeout': True}
        continue
    counts = collections.Counter()
    for line in p.stdout.splitlines():
        if name == 'mirror':
            m = re.search(r'up#\d+ POST /backend-api/f/conversation -> (\d+)', line)
            if m:
                counts['send_status_' + m[1]] += 1
            for marker in ['send stream saw completion marker', 'send stream end ok=True', 'send stream end ok=False']:
                if marker in line:
                    counts[marker] += 1
            if 'send rejected by upstream:' in line:
                counts['send_rejections'] += 1
        else:
            stamp = re.search(r'\[([^\]]+)\]', line)
            if not stamp:
                continue
            try:
                at = dt.datetime.strptime(stamp[1], '%d/%b/%Y:%H:%M:%S %z')
            except ValueError:
                continue
            if not begin <= at <= finish:
                continue
            m = re.search(r'"POST /backend-api/f/conversation(?:\?[^ ]*)? HTTP/[^" ]+" (\d+)', line)
            if m:
                counts['send_status_' + m[1]] += 1
    report[name] = {'ssh_exit': p.returncode, 'counts': dict(counts),
                    'three_sends_observed': sum(v for k, v in counts.items() if k.startswith('send_status_')) == 3,
                    'no_send_403_observed': bool(counts.get('send_status_200')) and not counts.get('send_status_403')}
Path(sys.argv[2]).write_text(json.dumps(report, indent=2) + '\n')
print(json.dumps(report, indent=2))
raise SystemExit(0 if all(
    report[name].get('ssh_exit') == 0
    and report[name].get('three_sends_observed')
    and report[name].get('no_send_403_observed')
    and report[name]['counts'].get('send_status_200') == 3
    for name in ('mirror', 'ovh_nginx', 'jump_nginx')
) else 1)
