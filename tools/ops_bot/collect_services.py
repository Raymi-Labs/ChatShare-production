#!/usr/bin/env python3
"""Host-only fixed service observations. No caller-controlled commands or paths."""
import json
import os
from pathlib import Path
import subprocess
import time
from tempfile import NamedTemporaryFile
from datetime import datetime
from zoneinfo import ZoneInfo

TARGET=Path('/opt/hermes-ops/shared/services.json')


def run(args):
    r=subprocess.run(args,capture_output=True,text=True,timeout=20,check=True)
    return r.stdout


def collect():
    result={'generated_at':datetime.now(ZoneInfo('America/New_York')).isoformat(timespec='seconds'),
            'containers':[],'failed_units':[],'errors':[]}
    try:
        ids=run(['docker','ps','-q']).split()
        if ids:
            data=json.loads(run(['docker','inspect',*ids]))
            for c in data:
                state=c['State']
                result['containers'].append(dict(name=c['Name'].lstrip('/'),image_id=c['Image'],
                    revision=(c['Config'].get('Labels') or {}).get('org.opencontainers.image.revision'),
                    status=state['Status'],health=state.get('Health',{}).get('Status','not_configured'),
                    started_at=state['StartedAt'],restarts=c['RestartCount'],oom_killed=state['OOMKilled']))
        # Stats are bounded, contain no env, command line, logs, mount paths or secrets.
        lines=run(['docker','stats','--no-stream','--format','{{json .}}']).splitlines()
        result['resources']=[{k:v for k,v in json.loads(line).items() if k in ('Name','CPUPerc','MemUsage','MemPerc','PIDs','NetIO','BlockIO')} for line in lines]
    except (OSError,ValueError,subprocess.SubprocessError):
        result['errors'].append('container_observation_failed')
    try:
        lines=run(['systemctl','--failed','--plain','--no-legend','--no-pager']).splitlines()
        result['failed_units']=[line.split()[0] for line in lines if line.strip()]
    except (OSError,subprocess.SubprocessError):result['errors'].append('systemd_observation_failed')
    try:
        result['uptime_seconds']=int(float(Path('/proc/uptime').read_text().split()[0]))
        mem={k:int(v.strip().split()[0]) for k,v in (line.split(':',1) for line in Path('/proc/meminfo').read_text().splitlines())}
        result['memory_kib']={k:mem[k] for k in ('MemTotal','MemAvailable','SwapTotal','SwapFree')}
    except (OSError,ValueError,KeyError):result['errors'].append('host_observation_failed')
    return result


def main():
    data=collect()
    try:
        import query_snapshots
        data['query_snapshot_tables']=query_snapshots.export()
    except Exception as exc:
        data['errors'].append('query_snapshot_failed_'+type(exc).__name__)
    reports=TARGET.parent/'reports'
    reports.mkdir(exist_ok=True,mode=0o755)
    # Share only the already sanitized reports, never the sender's credentials or ledger.
    source=Path('/opt/chatshare-bot/daily-reports')
    for original in sorted(source.glob('????-??-??.json'))[-30:]:
        if original.is_symlink():continue
        raw=original.read_bytes()
        if len(raw)>256*1024:continue
        value=json.loads(raw)
        value.pop('subjects',None)
        with NamedTemporaryFile(dir=reports,delete=False) as f:
            tmp=Path(f.name)
            try:
                os.fchmod(f.fileno(),0o644)
                f.write(json.dumps(value,ensure_ascii=False).encode())
                f.flush()
                os.fsync(f.fileno())
                os.replace(tmp,reports/original.name)
            finally:tmp.unlink(missing_ok=True)
    with NamedTemporaryFile(dir=TARGET.parent,delete=False) as f:
        path=Path(f.name)
        try:
            os.fchmod(f.fileno(),0o644)
            f.write(json.dumps(data,ensure_ascii=False).encode())
            f.flush()
            os.fsync(f.fileno())
            os.replace(path,TARGET)
        finally:path.unlink(missing_ok=True)
    print('ops_service_snapshot',len(data['containers']),len(data['errors']))


if __name__=='__main__':main()
