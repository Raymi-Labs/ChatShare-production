"""Invalidate only stale internal QQ query prompt caches; preserve every message."""
import json
import os
from pathlib import Path
import sqlite3

EPOCH='database-reader-20261113'


def refresh(database,backup):
    backup=Path(backup)
    if backup.exists():raise RuntimeError('prompt_backup_already_exists')
    with sqlite3.connect(database,timeout=5) as db:
        db.execute('BEGIN IMMEDIATE')
        candidates=db.execute("""SELECT s.id,s.system_prompt,s.system_prompt_hash,s.tool_names,
            COALESCE(p.prompt,s.system_prompt,'') FROM sessions s
            LEFT JOIN system_prompts p ON p.hash=s.system_prompt_hash WHERE s.source='qqbot'""").fetchall()
        selected=[r for r in candidates if EPOCH not in r[4] and
            ('query_db' in r[4] or 'ChatShare 内部运维查询助手' in r[4])]
        fd=os.open(backup,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        with os.fdopen(fd,'w') as f:
            json.dump([dict(id=r[0],system_prompt=r[1],system_prompt_hash=r[2],tool_names=r[3]) for r in selected],f)
            f.flush();os.fsync(f.fileno())
        for r in selected:
            db.execute('UPDATE sessions SET system_prompt=NULL,system_prompt_hash=NULL,tool_names=NULL WHERE id=?',(r[0],))
        return len(selected)


def restore(database,backup):
    with sqlite3.connect(database,timeout=5) as db:
        for row in json.loads(Path(backup).read_text()):
            db.execute('UPDATE sessions SET system_prompt=?,system_prompt_hash=?,tool_names=? WHERE id=?',
                       (row['system_prompt'],row['system_prompt_hash'],row['tool_names'],row['id']))
