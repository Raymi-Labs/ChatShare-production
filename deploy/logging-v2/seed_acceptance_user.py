"""Create (or reuse) one logging-v2 acceptance test user. Run INSIDE the
commercial acceptance site container:

    docker exec -i commercial-acceptance-site python - < seed_acceptance_user.py

* Refuses to run unless CHATSHARE_BASE_URL is the acceptance host and the DB
  path is the container's /state (the acceptance business-state mount).
* Uses the site's own Service.register path minus the mail challenge (no email
  is sent); the password is generated here and written to a 0600 seed file in
  the acceptance state directory. Nothing secret is printed.
* Never touches existing users. Idempotent: if the seed file exists, it is
  reused and no new user is created.
"""
import json
import os
import secrets
import sqlite3
import sys
import time

BASE = os.environ.get("CHATSHARE_BASE_URL", "")
DB = os.environ.get("CHATSHARE_DATABASE_PATH", "/state/business.sqlite3")
SEED = "/state/logging-v2-acceptance-user.json"

if "acceptance" not in BASE or not DB.startswith("/state/"):
    sys.exit("refused: not the acceptance site")

from chatshare_site import security  # noqa: E402

if os.path.exists(SEED):
    with open(SEED) as f:
        seed = json.load(f)
    print(json.dumps({"status": "reused", "email": seed["email"], "user_id": seed["user_id"]}))
    sys.exit(0)

email = f"logging-v2-{secrets.token_hex(4)}@example.invalid"
password = secrets.token_urlsafe(24)
uid = secrets.token_urlsafe(20)
at = int(time.time())
conn = sqlite3.connect(DB, timeout=10)
try:
    with conn:
        if conn.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            sys.exit("refused: email exists")
        conn.execute("INSERT INTO users(id,email,password_hash,verified_at,is_admin,created_at) VALUES (?,?,?,?,0,?)",
                     (uid, email, security.password_hash(password), at, at))
finally:
    conn.close()
fd = os.open(SEED, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"email": email, "password": password, "user_id": uid, "created_at": at,
               "purpose": "logging-v2 step 6 acceptance test user; keep, do not delete"}, f)
print(json.dumps({"status": "created", "email": email, "user_id": uid}))
