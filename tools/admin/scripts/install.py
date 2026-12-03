#!/usr/bin/env python3
"""Install only distributable skill files, never session state or credentials."""
import argparse
from pathlib import Path
import shutil
import sys

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--client', choices=['claude', 'codex'], required=True)
a = p.parse_args()
source = Path(__file__).resolve().parents[1]
target = Path.home() / ('.claude' if a.client == 'claude' else '.codex') / 'skills' / source.name
files = [Path('SKILL.md'), Path('scripts/admin.py'), Path('scripts/install.py'), Path('references/install.md'),
         Path('references/operations.md'), Path('references/acceptance.md')]
if target.exists():
    if all((target / f).is_file() and (target / f).read_bytes() == (source / f).read_bytes() for f in files):
        print('Already installed:', target)
        sys.exit(0)
    sys.exit('Existing skill differs; preserve and move it before installing: ' + str(target))
for file in files:
    (target / file).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source / file, target / file)
print('Installed:', target)
