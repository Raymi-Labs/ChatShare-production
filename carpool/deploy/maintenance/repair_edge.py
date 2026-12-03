"""One-time scoped repair; preserve logs/cursors/interlock and old unit files."""
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

OLD = Path('/opt/chatshare-edge-stage/collector-source-2a63ffe8e17d98d1fea5ce034bd2a10dc3348880')
ROOT = Path('/opt/chatshare-maintenance/edge-repair')

def run():
    os.umask(0o077)
    ROOT.mkdir(parents=True, exist_ok=False)
    module=Path(__file__).with_name('edge_empty_tls.py').read_bytes()
    source=OLD/'carpool/carpool/edge_record.py'
    old=source.read_text()
    needle='return validate(json.loads(raw, object_pairs_hook=unique))'
    assert old.count(needle)==1
    patched=old.replace('import json\n','import json\nfrom .edge_empty_tls import normalize\n',1).replace(needle,'return validate(normalize(json.loads(raw, object_pairs_hook=unique)))')
    identity=hashlib.sha256(patched.encode()+module).hexdigest()
    new=OLD.parent/('collector-source-'+identity)
    assert not new.exists()
    shutil.copytree(OLD,new)
    (new/'carpool/carpool/edge_record.py').write_text(patched)
    (new/'carpool/carpool/edge_empty_tls.py').write_bytes(module)
    units=Path('/etc/systemd/system')
    names=['chatshare-edge-collector.service','chatshare-edge-maintenance-origin.service']
    for name in names:shutil.copy2(units/name,ROOT/name)
    subprocess.run(['systemctl','stop','chatshare-edge-maintenance-origin.timer'],check=True)
    subprocess.run(['systemctl','stop','chatshare-edge-maintenance-origin.service'],check=True)
    collector=(units/names[0]).read_text().replace(str(OLD),str(new))
    maintenance=(units/names[1]).read_text().replace(str(OLD),str(new))
    maintenance=re.sub(r'(--expected-collector-unit-sha256 )\w+',r'\g<1>'+hashlib.sha256(collector.encode()).hexdigest(),maintenance)
    (units/names[0]).write_text(collector);(units/names[1]).write_text(maintenance)
    subprocess.run(['systemctl','daemon-reload'],check=True)
    # Validate all identity pins before releasing the prior safety interlock.
    sys.path.insert(0,str(new/'tools/ops_closeout'))
    from types import SimpleNamespace

    import collector_maintenance as m
    opts={k.replace('-','_'):v for k,v in re.findall(r'--(expected-[a-z-]+-sha256) ([a-f0-9]{64})',maintenance)}
    args=SimpleNamespace(role='origin',**opts)
    m.fresh_identity(args)
    m.expiry.tick('origin',m.rotation,apply=False)
    state=Path('/var/lib/chatshare-edge-collector')
    assert not (state/'rotation-origin.pending').exists()
    marker=state/'maintenance-origin.failed'
    assert marker.is_file() and not marker.is_symlink()
    assert (Path('/var/log/chatshare-edge')/'edge-origin.log').stat().st_size < m.THRESHOLD
    # Preserve failed attempt for audit; do not discard or reset the log cursor.
    shutil.copy2(marker,ROOT/'maintenance-origin.failed')
    marker.rename(state/'maintenance-origin.recovered-20261023')
    subprocess.run(['systemctl','restart','chatshare-edge-collector.service'],check=True)
    subprocess.run(['systemctl','start','chatshare-edge-maintenance-origin.service'],check=True)
    subprocess.run(['systemctl','start','chatshare-edge-maintenance-origin.timer'],check=True)
    print('edge_maintenance_recovered_with_logs_preserved')

if __name__=='__main__':run()
