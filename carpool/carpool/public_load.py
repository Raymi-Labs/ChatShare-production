"""Read existing, deduplicated upstream telemetry; never probe upstream for load."""
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

log = logging.getLogger(__name__)


def recent_on(conn, at):
    path = next((r[2] for r in conn.execute('PRAGMA database_list') if r[1] == 'main'), '')
    if not path:
        return None
    telemetry = Path(path + '.telemetry')
    if not telemetry.exists():
        return None
    try:
        with closing(sqlite3.connect(telemetry.as_uri() + '?mode=ro', uri=True, timeout=.1)) as c:
            latest = c.execute("SELECT max(at) FROM log_events WHERE source='mirror' AND at<=?", (at,)).fetchone()[0]
            if latest is None or latest < at - 60:
                return None  # Missing/stale observations are not proof of zero load.
            rows = c.execute("SELECT account_id,sum(at>?),count(*) FROM log_events "
                "WHERE at>? AND at<=? AND source='mirror' AND event='upstream.response' "
                "AND account_id<>'' GROUP BY account_id", (at-60, at-300, at)).fetchall()
            return {aid: (minute, five_minutes) for aid, minute, five_minutes in rows}
    except (sqlite3.Error, OSError):
        log.warning('account load telemetry unavailable; using task/seat occupancy')
        return None
