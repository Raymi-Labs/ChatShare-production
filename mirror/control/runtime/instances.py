#!/usr/bin/env python3
"""Generate five isolated example configs; never reads secrets or starts services."""
import argparse
import json
import re
from pathlib import Path

VMS = ('vm-plus-pool-1', 'vm-plus-pool-2', 'vm-plus-pool-3', 'vm-plus-pool-4', 'vm-pro-dual')


def configurations(version):
    if not re.fullmatch(r'\d+\.\d+\.\d+\.\d+', version):
        raise ValueError('full Chrome version required')
    return {vm: {
        'api_key': 'REPLACE_WITH_PRIVATE_RANDOM_RUNTIME_KEY', 'port': 8793+i,
        'profiles_dir': '/var/lib/chatshare-linux-chrome/'+vm+'/profiles',
        'chrome': '/usr/bin/google-chrome', 'chrome_version': version,
        'novnc_dir': '/opt/chatshare-novnc', 'cdp_port': 9223+i, 'vnc_port': 5901+i,
        'websockify_port': 6081+i, 'bridge_port': 11090+i, 'display': 91+i,
        'slots': {vm: {'timezone': 'REPLACE_WITH_PROBED_TIMEZONE', 'proxy_id': 'REPLACE_WITH_PANEL_PROXY_ID'}},
    } for i, vm in enumerate(VMS)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--version', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for vm, data in configurations(args.version).items():
        with (args.output / (vm + '.example.json')).open('x') as handle:
            json.dump(data, handle, indent=2)
            handle.write('\n')
