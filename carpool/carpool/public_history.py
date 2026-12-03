"""History shortcuts: own past accounts plus content in currently held accounts.

The mirror displays the full upstream account list. This local index is only a
shortcut, never an alternate upstream or a transfer of creator attribution.
"""
from __future__ import annotations

import re


def affinity_on(conn, visitor_hash):
    # An issued but unused ticket is not a successful visit. Content claims and
    # completed tasks also preserve affinity for pre-release browser sessions.
    return dict(conn.execute('''SELECT account_id,MAX(at) FROM (
        SELECT l.account_id,MAX(t.used_at) AS at FROM pb_leases l
        JOIN pb_tickets t USING(lease_id)
        WHERE l.visitor_hash=? AND t.used_at IS NOT NULL GROUP BY l.account_id
        UNION ALL
        SELECT p.account_id,MAX(p.created_at) FROM pb_content p
        JOIN pb_owners o ON o.id=p.owner_id WHERE o.visitor_hash=? GROUP BY p.account_id
        UNION ALL
        SELECT l.account_id,MAX(t.finished_at) FROM pb_leases l
        JOIN pb_tasks t USING(lease_id) WHERE l.visitor_hash=?
        AND t.state='completed' AND t.kind<>'upload' GROUP BY l.account_id
        ) GROUP BY account_id''', (visitor_hash, visitor_hash, visitor_hash)))


def reference_on(conn, account_id, content_id, at):
    """Caller must have validated this task's conversation ownership first."""
    conn.execute('''INSERT INTO pb_conversation_titles(account_id,content_id,activity_at)
        VALUES (?,?,?) ON CONFLICT(account_id,content_id) DO UPDATE SET
        activity_at=MAX(activity_at,excluded.activity_at)''', (account_id, content_id, at))


def titles_on(conn, account_id, seat, binding_id, titles, at):
    # Delayed mirror outbox entries are valid after lease release. Stable owners
    # are never reused; title writes cannot claim new content or change owners.
    owner = conn.execute("SELECT id FROM pb_owners WHERE account_id=? "
        "AND 'pb-'||id=? AND 'b-'||id=?", (account_id, seat, binding_id)).fetchone()
    if owner is None:
        return 0
    count = 0
    for cid, title in titles.items():
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', cid):
            continue
        owned = conn.execute('SELECT created_at FROM pb_content WHERE account_id=? '
            'AND content_id=?', (account_id, cid)).fetchone()
        if owned is None:
            continue
        title = ' '.join(title.split())[:200]
        count += conn.execute('''INSERT INTO pb_conversation_titles VALUES (?,?,?,?)
            ON CONFLICT(account_id,content_id) DO UPDATE SET title=excluded.title
            WHERE title<>excluded.title''', (account_id, cid, title, owned['created_at'])).rowcount
    return count


def list_on(conn, visitor_hash, page=1):
    limit = 30
    join = '''FROM pb_conversation_titles h JOIN pb_content p
        ON p.account_id=h.account_id AND p.content_id=h.content_id
        JOIN pb_owners o ON o.id=p.owner_id AND o.account_id=p.account_id
        JOIN accounts a ON a.account_id=p.account_id WHERE (o.visitor_hash=? OR EXISTS (
        SELECT 1 FROM pb_leases l WHERE l.visitor_hash=? AND l.account_id=p.account_id
        AND l.released_at IS NULL AND (l.activity_at>? OR EXISTS (
        SELECT 1 FROM pb_tasks t WHERE t.lease_id=l.lease_id AND t.state='running'))))'''
    from . import clock
    from .public_benefit import IDLE_SECONDS
    params = (visitor_hash, visitor_hash, clock.now() - IDLE_SECONDS)
    total = conn.execute('SELECT COUNT(*) ' + join, params).fetchone()[0]
    pages = max(1, (total+limit-1)//limit)
    page = min(max(1, page), pages)
    rows = conn.execute('SELECT h.content_id,h.title,h.activity_at,a.tier ' + join +
        ' ORDER BY h.activity_at DESC,h.account_id,h.content_id LIMIT ? OFFSET ?',
        (*params, limit, (page-1)*limit)).fetchall()
    return dict(items=[dict(r) for r in rows], total=total, page=page, pages=pages)
