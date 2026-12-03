#!/usr/bin/env bash
set -euo pipefail
if [[ ${1:-} != --apply ]]; then
  printf '%s\n' 'dry-run: install five runtime units and private bridge relay; does not start services'
  exit 0
fi
[[ $EUID -eq 0 ]] || exit 2
release=${2:-}
[[ "$release" =~ ^v[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?$ ]] || { printf '%s\n' 'Usage: install-instances.sh --apply vX.Y.Z' >&2; exit 2; }
root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
artifact="/opt/chatshare-linux-chrome/releases/$release"
[[ ! -e "$artifact" ]] || { printf '%s\n' 'Release directory already exists; refusing overwrite' >&2; exit 2; }
getent passwd chatshare-chrome >/dev/null || useradd --system --home /var/lib/chatshare-linux-chrome --shell /usr/sbin/nologin chatshare-chrome
install -d -m 0755 "$artifact/runtime"
install -d -m 0750 -o root -g chatshare-chrome /etc/chatshare-linux-chrome
for file in service.py capture.py session_import.py proxy_bridge.py requirements.txt; do
  install -m 0644 "$root/deploy/linux-chrome/$file" "$artifact/runtime/"
done
install -m 0644 "$root/carpool/deploy/chatshare-slot-worker/host_relay.py" "$artifact/"
printf '%s\n' "$release" > "$artifact/runtime/VERSION"
printf '%s\n' "$release" > "$artifact/RELAY_VERSION"
python3 -m venv "$artifact/.venv"
"$artifact/.venv/bin/pip" install -r "$artifact/runtime/requirements.txt"
python3 - "$root" "$artifact" <<'PY'
import hashlib,json,sys
from pathlib import Path
root,artifact=map(Path,sys.argv[1:])
units={}
for name,source,target in (
 ('runtime',root/'deploy/linux-chrome/chatshare-linux-chrome@.service',Path('/etc/systemd/system/chatshare-linux-chrome@.service')),
 ('relay',root/'carpool/deploy/chatshare-slot-worker/chatshare-host-relay.service',Path('/etc/systemd/system/chatshare-host-relay.service'))):
 text=source.read_text().replace('/opt/chatshare-linux-chrome',str(artifact))
 if name=='runtime': text=text.replace('WorkingDirectory='+str(artifact),'WorkingDirectory='+str(artifact/'runtime'))
 target.write_text(text)
 units[name]={'path':str(target),'sha256':hashlib.sha256(target.read_bytes()).hexdigest()}
vms=['vm-plus-pool-'+str(i) for i in range(1,5)]+['vm-pro-dual']
protocol={'version':1,'compatible_schema':19,'artifact_paths':{
 'runtime':str(artifact/'runtime'),'relay':str(artifact/'host_relay.py'),
 'chrome':'/opt/google/chrome/chrome','novnc':'/opt/chatshare-novnc'},
 'config_paths':['/etc/chatshare-linux-chrome/'+v+'.json' for v in vms], 'units':units}
(artifact/'config-schema.json').write_text(json.dumps(protocol,indent=2)+'\n')
PY
for vm in vm-plus-pool-1 vm-plus-pool-2 vm-plus-pool-3 vm-plus-pool-4 vm-pro-dual; do
  install -d -m 0700 -o chatshare-chrome -g chatshare-chrome "/var/lib/chatshare-linux-chrome/$vm"
done
systemctl daemon-reload
printf '%s\n' 'Installed, not started. Supply 0600 VM configs, verify bridge subnet, then start approved instances.'
