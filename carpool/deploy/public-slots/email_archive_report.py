"""Read-only archive counts. Never prints emails or changes notification state.

Usage: python3 email_archive_report.py /path/to/public.sqlite3
The table itself is the canonical archive, protected by the service DB permissions.
"""
import json
import sqlite3
import sys
from pathlib import Path

path=Path(sys.argv[1]).resolve()
c=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
print(json.dumps({
    'unique_emails':c.execute('SELECT count(DISTINCT email) FROM pb_email_archive').fetchone()[0],
    'by_tier':c.execute('SELECT tier,count(*),sum(confirmed_at IS NOT NULL),sum(last_cancelled_at IS NOT NULL) FROM pb_email_archive GROUP BY tier').fetchall(),
    'notice_versions':c.execute('SELECT notice_version,count(*) FROM pb_email_archive GROUP BY notice_version').fetchall(),
    'queue_rows_missing_archive':c.execute('SELECT count(*) FROM pb_queue q WHERE NOT EXISTS (SELECT 1 FROM pb_email_archive a WHERE a.email=q.email AND a.tier=q.tier)').fetchone()[0],
},ensure_ascii=False))
c.close()
