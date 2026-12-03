#!/usr/bin/env python3
"""M5 drill (commercial): create the ONE synthetic drill user in the drill site's own DB.

Run inside the site image with /state = /home/ubuntu/lv2drill/commercial/business-state.
Same method as deploy/logging-v2/seed_acceptance_user.py (site's own password_hash, no
mail sent). Writes the credentials to /state/drill-user.env (0600) for --env-file use.
Refuses unless CHATSHARE_BASE_URL is the lv2drill site. Idempotent.
"""
import json
import os
import secrets
import sqlite3
import sys
import time

if os.environ.get("CHATSHARE_BASE_URL") != "https://site.lv2drill.invalid":
    sys.exit("refused: not the lv2drill site")
SEED = "/state/drill-user.env"
if os.path.exists(SEED):
    print(json.dumps({"status": "reused"}))
    sys.exit(0)
from chatshare_site import security  # noqa: E402

email = f"lv2drill-{secrets.token_hex(4)}@example.invalid"
password = secrets.token_urlsafe(24)
at = int(time.time())
conn = sqlite3.connect("/state/business.sqlite3", timeout=10)
with conn:
    conn.execute("INSERT INTO users(id,email,password_hash,verified_at,is_admin,created_at) VALUES (?,?,?,?,0,?)",
                 (secrets.token_urlsafe(20), email, security.password_hash(password), at, at))
conn.close()
fd = os.open(SEED, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(f"DRILL_EMAIL={email}\nDRILL_PASSWORD={password}\n")
print(json.dumps({"status": "created"}))
