"""Announcements and support settings in the fleet database.

Announcements are shared publications with per-user reads, not a second
personal notification feed. Every mutation uses one SQLite transaction.
"""
from contextlib import contextmanager
import re
import sqlite3
import time
from urllib.parse import urlsplit
from uuid import uuid4

from utils import store


def migrate(conn):
    """Schema-only startup initialization; never run from a product GET."""
    conn.execute('''CREATE TABLE IF NOT EXISTS communications_announcements (
        announcement_id TEXT PRIMARY KEY,title TEXT NOT NULL,body TEXT NOT NULL,
        pinned INTEGER NOT NULL,status TEXT NOT NULL,created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,published_at INTEGER)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS communications_reads (
        announcement_id TEXT NOT NULL,email TEXT NOT NULL,read_at INTEGER NOT NULL,
        PRIMARY KEY(announcement_id,email))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS communications_support (
        id INTEGER PRIMARY KEY CHECK(id=1),contact_label TEXT NOT NULL,
        contact_value TEXT NOT NULL,contact_url TEXT NOT NULL)''')


@contextmanager
def _db():
    conn = None
    try:
        conn = store._connect()
        with conn:
            yield conn
    except sqlite3.Error as exc:
        raise store.StoreError('Communications storage unavailable') from exc
    finally:
        if conn is not None:
            conn.close()


_COLUMNS = 'announcement_id,title,body,pinned,status,created_at,updated_at,published_at'


def _item(row):
    if not row:
        return None
    item = dict(zip(_COLUMNS.split(','), row))
    item['date'] = time.strftime('%Y-%m-%d', time.localtime(item['published_at'] or item['created_at']))
    return item


def draft(title, body, pinned=False):
    title, body = str(title or '').strip(), str(body or '').strip()
    if not title or len(title) > 160 or not body or len(body) > 20000:
        raise ValueError('标题须为 1–160 字，正文须为 1–20000 字。')
    return {'title': title, 'body': body, 'pinned': bool(pinned)}


def save(title, body, pinned=False, announcement_id=''):
    fields = draft(title, body, pinned)
    now = int(time.time())
    with _db() as conn:
        if announcement_id:
            if not conn.execute('SELECT 1 FROM communications_announcements WHERE announcement_id=?',
                                (announcement_id,)).fetchone():
                raise LookupError('Announcement not found')
            conn.execute("UPDATE communications_announcements SET title=?,body=?,pinned=?,status='draft',updated_at=? WHERE announcement_id=?",
                         (*fields.values(), now, announcement_id))
        else:
            announcement_id = uuid4().hex
            conn.execute('INSERT INTO communications_announcements VALUES(?,?,?,?,?,?,?,?)',
                         (announcement_id, *fields.values(), 'draft', now, now, None))
    return announcement_id


def get(announcement_id, *, email='', published_only=True):
    with _db() as conn:
        result = _item(conn.execute('SELECT ' + _COLUMNS + ' FROM communications_announcements WHERE announcement_id=?',
                                    (announcement_id,)).fetchone())
        if not result or (published_only and result['status'] != 'published'):
            return None
        result['read'] = bool(conn.execute('SELECT 1 FROM communications_reads WHERE announcement_id=? AND email=?',
                                           (announcement_id, email)).fetchone())
        return result


def list_announcements(email='', *, admin=False, limit=100):
    with _db() as conn:
        rows = conn.execute('SELECT ' + ','.join('a.' + c for c in _COLUMNS.split(',')) +
                            ',r.read_at FROM communications_announcements a LEFT JOIN communications_reads r '
                            'ON r.announcement_id=a.announcement_id AND r.email=? ' +
                            ('' if admin else "WHERE a.status='published' ") +
                            'ORDER BY COALESCE(a.published_at,a.created_at) DESC,a.announcement_id '
                            'LIMIT ?', (email, max(1, min(int(limit), 200)))).fetchall()
        return [{**_item(row[:-1]), 'read': row[-1] is not None, 'summary': row[2][:140]} for row in rows]


def set_published(announcement_id, published):
    now = int(time.time())
    with _db() as conn:
        cursor = conn.execute('UPDATE communications_announcements SET status=?,updated_at=?, '
                              'published_at=CASE WHEN ? THEN COALESCE(published_at,?) ELSE published_at END '
                              'WHERE announcement_id=?',
                              ('published' if published else 'withdrawn', now, bool(published), now, announcement_id))
        if not cursor.rowcount:
            raise LookupError('Announcement not found')


def mark_read(announcement_id, email):
    with _db() as conn:
        # Writer lock makes publication status check and the read fact atomic.
        conn.execute('BEGIN IMMEDIATE')
        if not conn.execute("SELECT 1 FROM communications_announcements WHERE announcement_id=? AND status='published'",
                            (announcement_id,)).fetchone():
            raise LookupError('Announcement not found')
        conn.execute('INSERT OR IGNORE INTO communications_reads VALUES(?,?,?)',
                     (announcement_id, email, int(time.time())))


def support():
    with _db() as conn:
        row = conn.execute('SELECT contact_label,contact_value,contact_url FROM communications_support WHERE id=1').fetchone()
        return dict(zip(('contact_label', 'contact_value', 'contact_url'), row)) if row else {}


def save_support(contact_label, contact_value, contact_url):
    values = tuple(str(value or '').strip() for value in (contact_label, contact_value, contact_url))
    label, value, url = values
    if any(values):
        if not label or not value or not url or len(label) > 80 or len(value) > 240 or len(url) > 2000:
            raise ValueError('请完整填写客服名称、联系方式与链接。')
        parsed = urlsplit(url)
        safe = not any(c.isspace() or ord(c) < 32 for c in url)
        safe &= (parsed.scheme == 'https' and bool(parsed.hostname) and not parsed.username and not parsed.password
                 or parsed.scheme == 'mailto' and bool(re.fullmatch(r'[^@\s/?#]+@[^@\s/?#]+', parsed.path))
                 and not parsed.query and not parsed.fragment and not parsed.netloc)
        if not safe:
            raise ValueError('客服链接仅支持 HTTPS 网页或 mailto 邮箱。')
    with _db() as conn:
        conn.execute('INSERT INTO communications_support VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                     'contact_label=excluded.contact_label,contact_value=excluded.contact_value,contact_url=excluded.contact_url', values)


def has_unread(email):
    with _db() as conn:
        return conn.execute("""SELECT 1 FROM communications_announcements a
            WHERE a.status='published' AND NOT EXISTS
            (SELECT 1 FROM communications_reads r WHERE r.announcement_id=a.announcement_id AND r.email=?)
            LIMIT 1""", (email,)).fetchone() is not None


def mark_seen(announcement_ids, email):
    """Acknowledge only the published items actually rendered, never future posts."""
    ids = list(dict.fromkeys(announcement_ids))
    if len(ids) > 200 or any(not isinstance(i, str) or not i or len(i) > 64 for i in ids):
        raise ValueError('无效的公告列表')
    with _db() as conn:
        now = int(time.time())
        conn.executemany("""INSERT OR IGNORE INTO communications_reads
            SELECT announcement_id,?,? FROM communications_announcements
            WHERE announcement_id=? AND status='published'""", [(email, now, i) for i in ids])
