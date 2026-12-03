"""Production mirror liveness only; release tag verification is a deploy step."""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

STATE = Path('/opt/chatshare-alerts/image_state.json')
CONTAINERS = {
    'commercial': 'commercial-production-mirror',
    'public': 'chatshare-public-production-mirror-1',
}


def inspect_running(name):
    try:
        return json.loads(subprocess.check_output(
            ['docker','inspect','--type','container','--format','{{json .State.Running}}',name],
            stderr=subprocess.DEVNULL,text=True,timeout=20)) is True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def previous_stops(path):
    try:
        data = json.loads(path.read_text())
        if not isinstance(data,dict) or not isinstance(data.get('signature'),list):
            return set()
        # Old state stored [channel, is_running, image_id]. Ignore the image ID.
        return {row[0] for row in data['signature']
                if isinstance(row,list) and len(row) in (2,3) and isinstance(row[0],str)
                and row[0] in CONTAINERS and row[1] is False}
    except (OSError, ValueError):
        return set()


def save(path, running):
    with NamedTemporaryFile(dir=path.parent,delete=False,mode='w',encoding='utf-8') as stream:
        tmp = Path(stream.name)
        try:
            json.dump({'signature':[[channel,up] for channel,up in running.items()],
                       'at':int(time.time())},stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp,path)
        finally:
            tmp.unlink(missing_ok=True)


def notify_mirror_stop(message):
    sys.path.insert(0,'/opt/chatshare-bot')
    import notify
    return notify.send(message)


def run(path=STATE, *, check=False, inspect=inspect_running, send=notify_mirror_stop):
    running = {channel:inspect(name) for channel,name in CONTAINERS.items()}
    stopped = {channel for channel,up in running.items() if not up}
    if check:
        return running
    new_stops = stopped - previous_stops(path)
    if new_stops:
        lines = [f'{channel} 镜像容器 {CONTAINERS[channel]} 不在运行'
                 for channel in sorted(new_stops)]
        try:
            send('【ChatShare 镜像运行告警】'+'。'.join(lines)+'。请核对容器状态和启动日志。')
            print('ALERT SENT')
        except Exception as exc:
            print('ALERT FAILED',type(exc).__name__)
    save(path,running)
    return running


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true',help='observe only; no notification or state change')
    args=parser.parse_args()
    running=run(check=args.check)
    print(json.dumps({'running':running,'problems':sum(not up for up in running.values())}))


if __name__=='__main__':
    main()
