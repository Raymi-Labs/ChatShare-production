import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0,str(Path(__file__).parent))
import query_mcp as q


class API:
    def __init__(self,tables):
        self.tables=tables
        self.paths=[]
    def get(self,path):
        from urllib.parse import parse_qs, urlsplit
        self.paths.append(path)
        u=urlsplit(path);parts=u.path.split('/')
        table=parts[3].replace('-','_')+'_'+parts[5].replace('-','_')
        args=parse_qs(u.query)
        page=int(args.get('page',['1'])[0])
        rows=self.tables[table]
        return dict(rows=rows[(page-1)*50:page*50],total=len(rows),page=page,page_size=50,
                    columns=[c for c in rows[0] if c!='_id'])


def test_all_advertised_resources_have_fixed_readonly_paths():
    for table,(source,resource) in q.TABLES.items():
        api=API({table:[dict(id='one',_id='one')]})
        assert q.listing(api,table)['total']==1
        assert api.paths[0].startswith('/api/manage/'+source+'/data/'+resource+'?')
    api=q.API()
    for path in ('https://evil.test/','/api/manage/commercial-business/operations','/api/auth/logout'):
        with pytest.raises(q.Failure):api._request(path)
    with pytest.raises(q.Failure):api._request('/api/session',{})
    with pytest.raises(q.Failure):q.listing(None,'../accounts')


def test_full_pagination_join_latest_and_timezone():
    payments=[dict(_id=str(i),provider_txn=str(i),order_id='o',price_cents=i,received_at=1794572482+i) for i in range(125)]
    api=API(dict(commercial_business_payments=payments,
                 commercial_business_orders=[dict(_id='o',id='o',user_id='u')],
                 commercial_business_customers=[dict(_id='u',id='u',email='synthetic@example.test')]))
    specs=[{'table':t} for t in api.tables]
    result=q.analyze(api,specs,'''SELECT p.price_cents/100.0,et_time(p.received_at),u.email
        FROM commercial_business_payments p JOIN commercial_business_orders o ON p.order_id=o.id
        JOIN commercial_business_customers u ON o.user_id=u.id WHERE p.price_cents>0
        ORDER BY p.received_at DESC LIMIT 1''')
    assert result['rows']==[[1.24,'2026-11-13T07:23:26-05:00','synthetic@example.test']]
    assert result['sources'][0]['rows']==125 and len(api.paths)==5
    r=q.analyze(api,[specs[0]],'SELECT COUNT(*),SUM(price_cents) FROM commercial_business_payments')
    assert r['rows']==[[125,sum(range(125))]]


@pytest.mark.parametrize('sql',[
    'DELETE FROM commercial_business_payments',
    'SELECT * FROM sqlite_master',
    "ATTACH DATABASE '/tmp/secret' AS secret",
    "SELECT load_extension('/tmp/exploit')",
    "SELECT readfile('/etc/passwd')",
    "SELECT randomblob(1000000000)",
    'SELECT 1; DROP TABLE commercial_business_payments',
    'WITH r AS (SELECT 1) DELETE FROM commercial_business_payments',
])
def test_mutations_files_and_unsafe_functions_denied(sql):
    api=API({'commercial_business_payments':[dict(_id='1',price_cents=1)]})
    with pytest.raises(q.Failure):q.analyze(api,[{'table':'commercial_business_payments'}],sql)


def test_result_truncation_and_incomplete_pages_not_totals():
    table='commercial_business_payments'
    api=API({table:[dict(_id=str(i),price_cents=i) for i in range(125)]})
    result=q.analyze(api,[{'table':table}],'SELECT * FROM '+table)
    assert result['truncated'] and len(result['rows'])==100
    api.tables[table][51]['_id']='1'
    with pytest.raises(q.Failure,match='data_changed'):q.analyze(api,[{'table':table}],'SELECT COUNT(*) FROM '+table)


def test_secret_projection_redaction_and_bad_columns():
    table='commercial_business_customers'
    api=API({table:[dict(_id='1',email='safe@example.test',password_hash='secret')]})
    with pytest.raises(q.Failure,match='unsafe_columns'):q.listing(api,table)
    assert q.clean({'password':'secret','email':'a@b.test','note':'token=hidden'})=={'email':'a@b.test','note':'token=[REDACTED]'}
    value=q.clean('Bearer secret-value socks5h://user:pass@host')
    assert 'secret-value' not in value and 'user:pass' not in value


def test_stdio_and_no_mutation_tool(monkeypatch,capsys):
    monkeypatch.setattr(sys,'stdin',io.StringIO(json.dumps(dict(jsonrpc='2.0',id=1,method='tools/list'))+'\n'+
        json.dumps(dict(jsonrpc='2.0',id=2,method='tools/call',params=dict(name='execute',arguments={'sql':'DELETE'})))+'\n'))
    q.serve(API({}))
    a,b=[json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all(t['annotations']['readOnlyHint'] for t in a['result']['tools'])
    assert b['result']['isError']


def test_large_snapshot_full_count_join_filter_stale_and_no_internal_metadata(tmp_path,monkeypatch):
    import time

    import query_snapshots
    src=tmp_path/'source.sqlite3'
    with sqlite3.connect(src) as db:
        db.execute('CREATE TABLE pb_tasks(task_id TEXT,state TEXT,started_at INTEGER,secret TEXT)')
        db.executemany('INSERT INTO pb_tasks VALUES (?,?,?,?)',[(str(i),'completed',100+i,'never exported') for i in range(12001)])
    target=tmp_path/'projected.sqlite3'
    table='public_business_tasks'
    query_snapshots.export(target,{table:(str(src),'pb_tasks','task_id,state,started_at','')})
    monkeypatch.setattr(q,'SNAPSHOT_PATH',str(target))
    api=API({})
    r=q.analyze(api,[{'table':table}],'SELECT COUNT(*) FROM '+table)
    assert r['rows']==[[12001]] and r['sources'][0]['source']=='periodic_readonly_projection' and api.paths==[]
    assert q.analyze(api,[{'table':table}],'SELECT COUNT(*) FROM '+table+' WHERE started_at>?',[12000])['rows']==[[100]]
    with pytest.raises(q.Failure):q.analyze(api,[{'table':table}],'SELECT * FROM observed.snapshot_meta')
    with pytest.raises(q.Failure):q.analyze(api,[{'table':table}],'SELECT secret FROM '+table)
    with sqlite3.connect(target) as db:db.execute('UPDATE snapshot_meta SET generated_at=?',(int(time.time())-601,))
    with pytest.raises(q.Failure,match='stale'):q.analyze(api,[{'table':table}],'SELECT COUNT(*) FROM '+table)
