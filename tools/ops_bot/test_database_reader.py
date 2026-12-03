import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0,str(Path(__file__).parent))
from database_reader import Failure, Reader, case_only


def test_admin_case_socket_disallows_other_reader_operations(monkeypatch):
    reader=Reader({})
    monkeypatch.setattr(reader,'support_case',lambda key,hours: (key,hours))
    assert case_only(reader,{'op':'support_case','key':'case-fixture'}) == ('case-fixture',72)
    for request in ({'op':'catalog'},{'op':'schema'},{'op':'query','sql':'SELECT 1'},
                    {'op':'support_case','key':'case-fixture','sql':'SELECT 1'}):
        with pytest.raises(Failure,match='unknown_readonly_operation'):
            case_only(reader,request)


def test_case_clock_works_without_fixture_overrides():
    result=case_only(Reader({}),{'op':'support_case','key':'case-fixture','hours':1})
    assert type(result['observed_at']) is int
    assert result['observed_at']-result['identity_event_window_start']==3600


@pytest.fixture
def reader(tmp_path):
    p=tmp_path/'business.sqlite3'
    with sqlite3.connect(p) as c:
        c.executescript('''CREATE TABLE users(id TEXT PRIMARY KEY,email TEXT,password_hash TEXT);
        CREATE TABLE orders(id TEXT PRIMARY KEY,user_id TEXT,detail TEXT,amount INTEGER);
        CREATE INDEX by_user ON orders(user_id);
        CREATE TABLE events(id INTEGER PRIMARY KEY,at INTEGER,state TEXT);''')
        c.execute('INSERT INTO users VALUES (?,?,?)',('u','synthetic@example.test','password-never-return'))
        c.execute('INSERT INTO orders VALUES (?,?,?,?)',('o','u',json.dumps({'reason':'safe','session_token':'top-secret','nested':{'api_key':'nested-secret'}}),3100))
        c.executemany('INSERT INTO events VALUES (?,?,?)',[(i,i,'ok') for i in range(12001)])
    return Reader({'business':str(p)})


def test_schema_and_complete_aggregates(reader):
    assert len(reader.schema('business')['tables'])==3
    users=reader.schema('business','users')['tables'][0]
    assert not next(c for c in users['columns'] if c['name']=='password_hash')['readable']
    assert reader.schema('business','orders')['tables'][0]['indexes']
    r=reader.query(['business'],'SELECT COUNT(*),MIN(at),MAX(at) FROM business__events')
    assert r['rows']==[[12001,0,12000]] and not r['truncated']
    r=reader.query(['business'],'SELECT u.email,o.amount FROM business__orders o JOIN business__users u ON u.id=o.user_id')
    assert r['rows']==[['synthetic@example.test',3100]]
    r=reader.query(['business'],'SELECT * FROM business__events ORDER BY id')
    assert len(r['rows'])==200 and r['truncated']
    assert reader.query(['business'],'SELECT id FROM business__events WHERE id>? ORDER BY id LIMIT 1',[199])['rows']==[[200]]


@pytest.mark.parametrize('sql',[
    'DELETE FROM business__orders',
    'SELECT password_hash FROM business__users',
    "SELECT id FROM business__users WHERE password_hash LIKE 'p%'",
    'SELECT email FROM raw0.users',
    'SELECT COUNT(*) FROM raw0.users',
    'SELECT * FROM sqlite_master',
    "SELECT readfile('/etc/passwd')",
    "SELECT load_extension('/tmp/x')",
    "ATTACH DATABASE '/etc/passwd' AS x",
    'SELECT 1; DROP TABLE business__users',
    'PRAGMA database_list',
    'WITH x AS (SELECT 1) UPDATE business__orders SET amount=0',
])
def test_write_secret_inference_raw_and_files_denied(reader,sql):
    with pytest.raises(Failure):reader.query(['business'],sql)


def test_json_secrets_removed_before_filter_and_extract(reader):
    from database_reader import safe_value
    assert json.loads(safe_value(json.dumps({'Authorization':'opaque','密码':'opaque','ST':'opaque','at':123})))=={'at':123}
    r=reader.query(['business'],"SELECT json_extract(detail,'$.session_token'),json_extract(detail,'$.nested.api_key'),json_extract(detail,'$.reason') FROM business__orders")
    assert r['rows']==[[None,None,'safe']]
    assert reader.query(['business'],"SELECT COUNT(*) FROM business__orders WHERE detail LIKE '%top-secret%'")['rows']==[[0]]


def test_unknown_source_and_operation(reader):
    with pytest.raises(Failure):reader.schema('/etc/passwd')
    with pytest.raises(Failure):reader.dispatch({'op':'execute','sql':'DELETE'})
    with pytest.raises(Failure):reader.dispatch({'op':'catalog','path':'/tmp/x'})


def test_expensive_query_stops_at_deadline(reader,monkeypatch):
    import database_reader
    ticks=iter([0]+[11]*100)
    monkeypatch.setattr(database_reader.time,'monotonic',lambda:next(ticks,11))
    with pytest.raises(Failure,match='timeout'):
        reader.query(['business'],'WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x WHERE n<100000000) SELECT SUM(n) FROM x')


def test_reader_does_not_change_database(reader):
    p=Path(reader.paths['business']);before=p.read_bytes()
    reader.query(['business'],'SELECT COUNT(*) FROM business__orders')
    assert p.read_bytes()==before


def test_qq_prompt_upgrade_keeps_history_and_other_sessions(tmp_path):
    from refresh_query_prompts import EPOCH, refresh, restore
    p=tmp_path/'state.db';backup=tmp_path/'before.json'
    with sqlite3.connect(p) as c:
        c.executescript('CREATE TABLE sessions(id,source,system_prompt,system_prompt_hash,tool_names); CREATE TABLE system_prompts(hash,prompt); CREATE TABLE messages(session_id,content);')
        c.executemany('INSERT INTO system_prompts VALUES (?,?)',[('old','Use query_db'),('new',EPOCH)])
        c.executemany('INSERT INTO sessions VALUES (?,?,?,?,?)',[('old','qqbot',None,'old','oldtools'),('other','tool',None,'old',None),('new','qqbot',None,'new',None)])
        c.execute('INSERT INTO messages VALUES (?,?)',('old','keep my history'))
    assert refresh(p,backup)==1
    with sqlite3.connect(p) as c:
        assert c.execute("SELECT system_prompt_hash FROM sessions WHERE id='old'").fetchone()==(None,)
        assert c.execute("SELECT system_prompt_hash FROM sessions WHERE id='other'").fetchone()==('old',)
        assert c.execute('SELECT content FROM messages').fetchone()==('keep my history',)
    restore(p,backup)
    with sqlite3.connect(p) as c:assert c.execute("SELECT system_prompt_hash,tool_names FROM sessions WHERE id='old'").fetchone()==('old','oldtools')
