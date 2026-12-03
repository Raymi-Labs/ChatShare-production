"""Durable sidebar tombstones and local Remix identity regression tests."""
import importlib
import json
from pathlib import Path
import sqlite3

import pytest
from fastapi import HTTPException

from gateway import chat_access
from utils import store
from test_chat_access import contexts, bound


def test_deleted_history_keeps_owner_and_cannot_be_reclaimed(contexts):
    plus, pro = contexts['plus'], contexts['pro']
    with bound(plus):
        assert chat_access.save_conversation(plus.owner, 'deleted', 'Private title', 'now')
        assert chat_access.update_conversation('deleted', {'is_visible': False})
        assert chat_access.history() == []
        assert not chat_access.save_conversation(plus.owner, 'deleted', 'Late answer', 'later')
        assert not chat_access.update_conversation('deleted', {'is_visible': True})
    with bound(pro):
        assert not chat_access.save_conversation(pro.owner, 'deleted', 'Stolen title', 'later')
        assert not chat_access.update_conversation('deleted', {'title': 'Stolen title'})
    with sqlite3.connect(store._db_path()) as conn:
        assert conn.execute('SELECT seed,account,title,is_visible FROM conversations '
                            'WHERE conv_id=?', ('deleted',)).fetchone() == (
            plus.owner, plus.account_id, 'Private title', 0)


def test_metadata_cannot_change_owner_account_or_resurrect_other_rows(contexts):
    plus = contexts['plus']
    with bound(plus):
        assert chat_access.save_conversation(plus.owner, 'owned', 'Title', 'now')
        fields = chat_access.conversation_metadata({'title':'Renamed', 'seed':'attacker',
                                                    'account':'attacker-account', 'is_archived':True})
        assert fields == {'title':'Renamed', 'is_archived':True}
        assert chat_access.update_conversation('owned', fields)
        assert not chat_access.update_conversation('unknown', fields)
        assert chat_access.history()[0]['is_archived'] is True
    with store._connect() as conn:
        assert conn.execute('SELECT seed,account FROM conversations WHERE conv_id=?',
                            ('owned',)).fetchone() == (plus.owner, plus.account_id)


@pytest.mark.parametrize('payload', [None, [], {'title':{}}, {'is_archived':'false'},
                                     {'is_visible':0}])
def test_malformed_sidebar_mutations_fail_before_sql(contexts, payload):
    with bound(contexts['plus']):
        with pytest.raises(HTTPException) as exc:
            chat_access.conversation_metadata(payload)
        assert exc.value.status_code == 400


def test_legacy_database_adds_flags_without_losing_history(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / 'old.db')
    conn.execute('CREATE TABLE conversations (conv_id TEXT PRIMARY KEY,seed TEXT,account TEXT,'
                 'title TEXT,create_time TEXT,update_time TEXT)')
    conn.execute("INSERT INTO conversations VALUES ('old','owner','account','Old title','1','1')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(store, '_DB_PATH', str(tmp_path / 'old.db'))
    monkeypatch.setattr(store, '_INITIALIZED', False)
    store.init_db()
    with sqlite3.connect(tmp_path / 'old.db') as reopened:
        assert reopened.execute('SELECT title,is_archived,is_visible FROM conversations').fetchone() == (
            'Old title', 0, 1)


def test_gizmo_reference_table_uses_current_local_identity_without_static_sample(contexts, monkeypatch, tmp_path):
    (tmp_path / 'templates').symlink_to(Path(__file__).resolve().parents[1] / 'templates', target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    gpts = importlib.import_module('gateway.gpts')
    monkeypatch.setattr(gpts, 'gpts_context', ['private-static-credential', 'private-workspace'])
    for tier, context in contexts.items():
        with bound(context):
            table = gpts._local_gizmo_context()
        def decode(index):
            value = table[index]
            if isinstance(value, dict):
                return {decode(int(key[1:])): decode(item) for key, item in value.items()}
            if isinstance(value, list):
                return [decode(item) for item in value]
            return value
        data = decode(0)['routes/g.$gizmoId._index']['data']
        assert data['authStatus'] == 'logged_in'
        assert data['session']['account']['planType'] == tier
        assert data['session']['accessToken'] == ''
        assert data['user'] == data['session']['user']
        raw = json.dumps(table)
        assert 'private-' not in raw and context.owner not in raw


def test_metadata_failure_is_explicit_and_original_row_survives(contexts):
    context = contexts['plus']
    with bound(context):
        chat_access.save_conversation(context.owner, 'stable', 'Before', 'now')
        with store._connect() as conn:
            conn.execute("CREATE TRIGGER reject_sidebar BEFORE UPDATE ON conversations "
                         "BEGIN SELECT RAISE(ABORT, 'synthetic metadata failure'); END")
        with pytest.raises(HTTPException) as exc:
            chat_access.update_conversation('stable', {'title':'After', 'is_visible':False})
        assert exc.value.status_code == 503
        assert chat_access.history()[0]['title'] == 'Before'
