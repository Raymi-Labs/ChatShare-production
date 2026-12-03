"""Persistent host-operated release gate; no timer can reopen it mid-deployment."""
import json
from pathlib import Path

from .errors import MirrorControlError


class Draining(MirrorControlError):
    pass


def marker_on(conn):
    database = next(row[2] for row in conn.execute('PRAGMA database_list') if row[1] == 'main')
    return Path(database).with_name('deployment-drain.json') if database else None


def active_on(conn):
    marker = marker_on(conn)
    return marker is not None and marker.exists()


def require_open_on(conn, *, continuation=False):
    if active_on(conn):
        if continuation:
            try:
                if json.loads(marker_on(conn).read_text()).get('phase') == 'draining':
                    return
            except (ValueError, OSError):
                pass  # An unreadable gate stays closed.
        raise Draining('服务正在更新，已有任务会继续完成，请稍后发起新任务。')
