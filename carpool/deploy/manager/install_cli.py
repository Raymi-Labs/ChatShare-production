"""Install a versioned root-owned CLI without touching application state."""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE=Path(__file__).resolve().parent
FILES={
 'manager/chatshare_update.py':HERE/'chatshare_update.py',
 'manager/github_release.py':HERE/'github_release.py',
 'manager/compose.template.json':HERE/'compose.template.json',
 'release_evidence.py':HERE.parent/'release_evidence.py',
 'public-slots/promote_guarded.py':HERE.parent/'public-slots/promote_guarded.py',
 'public-slots/persistent_rollback.py':HERE.parent/'public-slots/persistent_rollback.py',
 'public-slots/drain.py':HERE.parent/'public-slots/drain.py',
}


def install(prefix,bin_dir,version):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}',version):
        raise ValueError('invalid_version')
    prefix,bin_dir=Path(prefix).resolve(),Path(bin_dir).resolve()
    prefix.mkdir(mode=0o755,parents=True,exist_ok=True)
    bin_dir.mkdir(mode=0o755,parents=True,exist_ok=True)
    with (prefix/'.install.lock').open('a') as handle:
        fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        return install_locked(prefix,bin_dir,version)


def install_locked(prefix,bin_dir,version):
    current=prefix/'current'
    wrapper=bin_dir/'chatshare-update'
    if (current.exists() or current.is_symlink()) and not current.is_symlink():
        raise ValueError('current_is_not_managed_symlink')
    if wrapper.is_symlink() or (wrapper.exists() and 'chatshare-manager-managed' not in wrapper.read_text()):
        raise ValueError('existing_command_not_owned')
    hashes={name:hashlib.sha256(source.read_bytes()).hexdigest() for name,source in FILES.items()}
    destination=prefix/version
    if destination.exists():
        old=json.loads((destination/'manifest.json').read_text())
        if old.get('files')!=hashes or any(hashlib.sha256((destination/name).read_bytes()).hexdigest()!=digest for name,digest in hashes.items()):
            raise ValueError('immutable_tool_version_conflict')
    else:
        staging=Path(tempfile.mkdtemp(prefix='.install-',dir=prefix))
        try:
            for name,source in FILES.items():
                path=staging/name;path.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(source,path);path.chmod(0o644)
            (staging/'manifest.json').write_text(json.dumps({'version':version,'files':hashes}))
            for path in staging.rglob('*'):
                if path.is_dir():path.chmod(0o755)
            staging.chmod(0o755)
            subprocess.run(['python3',str(staging/'manager/chatshare_update.py'),'--help'],check=True,capture_output=True)
            staging.rename(destination)
        finally:
            if staging.exists():shutil.rmtree(staging)
    temporary=prefix/'.current-new'
    if temporary.is_symlink():temporary.unlink()
    temporary.symlink_to(destination);temporary.replace(current)
    text='#!/bin/sh\n# chatshare-manager-managed\n'
    quoted="'"+str(current/'manager/chatshare_update.py').replace("'","'\\''")+"'"
    text+='if [ "$(id -u)" -ne 0 ]; then\n  exec sudo -- python3 '+quoted+' "$@"\nfi\nexec python3 '+quoted+' "$@"\n'
    tmp=bin_dir/'.chatshare-update-new'
    tmp.write_text(text);tmp.chmod(0o755);tmp.replace(wrapper)
    return {'version':version,'command':str(wrapper),'application_services':'unchanged'}


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--version',required=True)
    p.add_argument('--prefix',default='/opt/chatshare-manager')
    p.add_argument('--bin-dir',default='/usr/local/bin')
    a=p.parse_args()
    if os.geteuid()!=0:raise SystemExit('需要 sudo')
    try: print(json.dumps(install(a.prefix,a.bin_dir,a.version),ensure_ascii=False))
    except Exception as e:raise SystemExit('安装失败：'+type(e).__name__)
