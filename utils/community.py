"""Account-scoped QQ reminders and unique-user interaction counts, in existing meta storage."""
from contextlib import closing
import hashlib
import json
import sqlite3

from utils import store

PREFIX = 'community-join:v1:'
GROUP_NUMBER = '1126584370'
# Decoded from the owner-provided templates/community-qq.png using Apple Vision.
JOIN_URL = 'https://qm.qq.com/q/ihirlYlh7O'
EVENTS = {'claim', 'manual', 'copy', 'open', 'download', 'joined'}


def record(email, sid, event):
    if event not in EVENTS or not sid:
        raise ValueError('不支持的入群操作')
    try:
        with store._WRITE_LOCK, closing(store._connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            user = conn.execute('SELECT user_id FROM user_auth WHERE email=?', (email,)).fetchone()
            if not user:
                raise ValueError('用户不存在')
            key = PREFIX + user[0]
            row = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            state = json.loads(row[0]) if row else {'sessions': [], 'actions': [], 'joined': False}
            session = hashlib.sha256(sid.encode()).hexdigest()
            show = False
            if event == 'claim':
                if not state['joined'] and len(state['sessions']) < 2 and session not in state['sessions']:
                    state['sessions'].append(session)
                    show = True
            elif event == 'joined':
                state['joined'] = True
            if event != 'claim' and event not in state['actions']:
                state['actions'].append(event)
            if show or event != 'claim':
                conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                             (key, json.dumps(state)))
            return {'show': show, 'joined': state['joined']}
    except sqlite3.Error as exc:
        raise store.StoreError('Community storage unavailable') from exc


def summary():
    result = dict.fromkeys(('reminded_users', 'auto_shows', 'manual', 'copy', 'open', 'download', 'joined'), 0)
    try:
        with closing(store._connect()) as conn:
            rows = conn.execute('SELECT value FROM meta WHERE key LIKE ?', (PREFIX + '%',))
            for row in rows:
                state = json.loads(row[0])
                result['reminded_users'] += bool(state['sessions'])
                result['auto_shows'] += len(state['sessions'])
                for action in ('manual', 'copy', 'open', 'download', 'joined'):
                    result[action] += action in state['actions']
    except sqlite3.Error as exc:
        raise store.StoreError('Community storage unavailable') from exc
    return result
