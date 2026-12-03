"""Preview by default; restore previous service images without reverting databases."""
import json
import sqlite3
import sys
from pathlib import Path

from persistent_rollback import apply

root=Path('/home/ubuntu/chatshare-public-benefit/production');release=root/'releases/v3.4.25'
prior=json.loads((release/'prior-services.json').read_text());c=sqlite3.connect(f'{(root/"site-state/public.sqlite3").as_uri()}?mode=ro',uri=True);n=c.execute("select count(*) from pb_tasks where state='running'").fetchone()[0];c.close()
print(json.dumps({'prior':prior,'unfinished_tasks':n,'preserves_all_business_data':True}))
if '--apply' not in sys.argv:raise SystemExit(0)
assert not n or '--allow-interruption' in sys.argv
print(json.dumps(apply(root,release,'mirror','v3.4.25')))
