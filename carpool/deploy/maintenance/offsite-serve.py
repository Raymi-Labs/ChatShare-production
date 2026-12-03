"""Forced SSH command: stream newest complete ciphertext; ignore caller command."""
import shutil
import sys
from pathlib import Path

root=Path('/var/lib/chatshare-offsite-origin')
files=sorted(p for p in root.glob('chatshare-*.cms') if p.is_file() and not p.is_symlink())
if not files:
    raise SystemExit(1)
p=files[-1]
if p.stat().st_size > 2*1024**3:
    raise SystemExit(1)
with p.open('rb') as f:
    shutil.copyfileobj(f,sys.stdout.buffer)
