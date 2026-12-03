"""Host-only SQL reader. Agents see protected views, never raw databases or paths."""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import sqlite3
import time

from query_mcp import clean, Failure, FUNCTIONS, ET, now

BUSINESS='/opt/chatshare-commercial-production/business-state/'
MIRROR='/opt/chatshare-commercial-production/state/'
PUBLIC='/home/ubuntu/chatshare-public-benefit/production/site-state/'
DATABASES={
    'commercial_business':BUSINESS+'business.sqlite3',
    'commercial_pool':MIRROR+'mirror.sqlite3',
    'public':PUBLIC+'public.sqlite3',
    'commercial_logs':MIRROR+'mirror.sqlite3.telemetry',
    'public_logs':PUBLIC+'public.sqlite3.telemetry',
    'commercial_business_audit':BUSINESS+'audit.sqlite3',
    'commercial_pool_audit':MIRROR+'audit.sqlite3',
    'public_audit':PUBLIC+'audit.sqlite3',
    'public_mirror_buffer':'/home/ubuntu/chatshare-public-benefit/production/mirror-state/telemetry.buffer',
}
SOCKET='/opt/query-broker/reader.sock'
SECRET=re.compile(r'password|secret|token|cookie|csrf|cipher|codex_rt|^jar$|^sid$|session_hash|session_ref|chrome_session|bundle_json|client_profile$|^key$|api.?key|access.?key|private_key|authorization|密码|密钥|验证码|口令|私钥',re.I)
SAFE_METADATA={'cookie_expires','credential_version','session_token_expires_at'}
STRUCTURED=re.compile(r'(^id$|_id$|_ref$|^state$|^status$|^email$|^tier$|^kind$|^source$|^category$|^event$|^action$|^error_class$|^phase$|^hop$|^name$|^role$|^purpose$|^provider$|^provider_txn$)')
JSON_FUNCTIONS={'json_extract','json_type','json_valid','json_array_length'}


def quote(value):return '"'+value.replace('"','""')+'"'


def hidden(column,typ):
    return (column not in SAFE_METADATA and bool(SECRET.search(column))) or 'BLOB' in typ.upper() or column=='data'


def safe_value(value):
    if isinstance(value,bytes):return '[BINARY OMITTED]'
    if not isinstance(value,str):return value
    # JSON must be sanitized BEFORE SQL predicates/functions can inspect it.
    try:
        parsed=json.loads(value)
    except (ValueError,RecursionError):parsed=None
    if isinstance(parsed,(dict,list)):
        def scrub(v):
            if isinstance(v,dict):return {k:scrub(x) for k,x in v.items() if not hidden(k,'') and k.lower() not in ('st','rt') and not (k.lower()=='at' and isinstance(x,str))}
            if isinstance(v,list):return [scrub(x) for x in v]
            return clean(v)
        value=json.dumps(scrub(parsed),ensure_ascii=False)
    value=clean(value)
    value=re.sub(r'(?i)([?&](?:token|key|ticket|signature|sig|code|session|auth|access_token)=)[^&#\s]+',r'\1[REDACTED]',value)
    return value


def describe(db,alias):
    tables=[]
    for name, in db.execute('SELECT name FROM '+quote(alias)+'.sqlite_master WHERE type=\'table\' AND name NOT LIKE \'sqlite_%\' ORDER BY name'):
        # Virtual tables may invoke extension code. Only physical tables are exposed.
        sql=db.execute('SELECT sql FROM '+quote(alias)+'.sqlite_master WHERE name=?',(name,)).fetchone()[0] or ''
        if re.match(r'\s*CREATE\s+VIRTUAL',sql,re.I):continue
        columns=[dict(name=r[1],type=r[2],primary_key=bool(r[5]),readable=not hidden(r[1],r[2]))
                 for r in db.execute('PRAGMA '+quote(alias)+'.table_info('+quote(name)+')')]
        indexes=[]
        for idx in db.execute('PRAGMA '+quote(alias)+'.index_list('+quote(name)+')').fetchall():
            indexes.append(dict(name=idx[1],unique=bool(idx[2]),columns=[x[2] for x in db.execute('PRAGMA '+quote(alias)+'.index_info('+quote(idx[1])+')')]))
        foreign_keys=[dict(table=r[2],column=r[3],target_column=r[4]) for r in db.execute('PRAGMA '+quote(alias)+'.foreign_key_list('+quote(name)+')')]
        tables.append(dict(name=name,columns=columns,indexes=indexes,foreign_keys=foreign_keys))
    return tables


class Reader:
    def __init__(self,paths=DATABASES):self.paths=paths

    def catalog(self):
        result=[]
        for alias,path in self.paths.items():
            p=Path(path)
            result.append(dict(database=alias,available=p.is_file(),size_bytes=p.stat().st_size if p.is_file() else None))
        return dict(databases=result,observed_at=now(),scope='current retained database contents; no backup files or credentials')

    def schema(self,database,table=None):
        if database not in self.paths:raise Failure('unknown_database')
        with closing(sqlite3.connect('file:'+self.paths[database]+'?mode=ro',uri=True,timeout=2)) as db:
            rows=describe(db,'main')
        if table is not None:rows=[r for r in rows if r['name']==table]
        for r in rows:r['query_table']=database+'__'+r['name']
        if table is None:
            rows=[dict(name=r['name'],query_table=r['query_table'],column_count=len(r['columns']),
                hidden_column_count=sum(not c['readable'] for c in r['columns'])) for r in rows]
        return dict(database=database,tables=rows,observed_at=now(),hidden_columns='credentials and binary content cannot be queried, filtered or sorted')

    def query(self,databases,sql,parameters=None):
        if (not isinstance(databases,list) or not 1<=len(databases)<=6 or len(set(databases))!=len(databases)
            or any(d not in self.paths for d in databases) or not isinstance(sql,str) or len(sql)>16000
            or not re.match(r'^\s*(SELECT|WITH)\b',sql,re.I) or not isinstance(parameters or [],list)
            or len(parameters or [])>100):raise Failure('invalid_database_query')
        started=now();deadline=time.monotonic()+10
        allowed={};views={}
        with closing(sqlite3.connect(':memory:',uri=True,timeout=2)) as db:
            db.execute('PRAGMA temp_store=MEMORY')
            db.set_progress_handler(lambda:time.monotonic()>deadline,1000)
            db.create_function('safe_value',1,safe_value,deterministic=True)
            db.create_function('et_time',1,lambda v:datetime.fromtimestamp(float(v),ET).isoformat() if v is not None else None)
            for i,name in enumerate(databases):
                raw='raw'+str(i)
                db.execute('ATTACH DATABASE ? AS '+quote(raw),('file:'+self.paths[name]+'?mode=ro',))
                db.execute('PRAGMA '+quote(raw)+'.cache_size=-2048')
                for table in describe(db,raw):
                    cols=[c for c in table['columns'] if c['readable']]
                    if not cols:continue
                    view=name+'__'+table['name']
                    views[view]=(raw,table['name']);allowed[(raw,table['name'])]={c['name'] for c in cols}
                    projection=[]
                    for col in cols:
                        expr=quote(col['name'])
                        if not STRUCTURED.search(col['name']) and not any(t in col['type'].upper() for t in ('INT','REAL','FLOAT','NUM','DOUBLE')):
                            expr='safe_value('+expr+')'
                        projection.append(expr+' AS '+quote(col['name']))
                    db.execute('CREATE TEMP VIEW '+quote(view)+' AS SELECT '+','.join(projection)+' FROM '+quote(raw)+'.'+quote(table['name']))
            referenced=set()
            def authorize(action,a,b,d,origin):
                if action in (sqlite3.SQLITE_SELECT,sqlite3.SQLITE_RECURSIVE):return sqlite3.SQLITE_OK
                if action==sqlite3.SQLITE_READ:
                    if d=='temp' and a in views:
                        referenced.add(views[a]);return sqlite3.SQLITE_OK
                    if origin in views and views[origin]==(d,a) and (b in allowed[(d,a)] or b==''):
                        referenced.add((d,a));return sqlite3.SQLITE_OK
                    # SQLite's count/rowid optimizer emits an extra zero-column read
                    # without view provenance, after authorizing the safe view.
                    if b=='' and (d,a) in referenced:return sqlite3.SQLITE_OK
                if action==sqlite3.SQLITE_FUNCTION and (b or '').lower() in FUNCTIONS|JSON_FUNCTIONS|{'safe_value'}:return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY
            db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,1024*1024)
            db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH,16000)
            db.set_authorizer(authorize)
            try:
                cur=db.execute(sql,parameters or [])
                columns=[c[0] for c in cur.description]
                rows=[];used=0;truncated=False
                for row in cur:
                    cleaned=[safe_value(v) for v in row]
                    size=len(json.dumps(cleaned,ensure_ascii=False).encode())
                    if len(rows)>=200 or used+size>80000:
                        truncated=True;break
                    rows.append(cleaned);used+=size
                return dict(columns=columns,rows=rows,truncated=truncated,databases=databases,
                    started_at=started,completed_at=now(),scope='all retained matching rows; result capped at 200 rows/80KB',
                    consistency='read transactions per database; not a globally synchronized snapshot',
                    continuation='use stable ORDER BY and keyset/SQL OFFSET; use substr for a large text field' if truncated else None)
            except sqlite3.Error as exc:
                if 'interrupt' in str(exc):raise Failure('query_timeout_use_indexed_time_or_id_filter') from None
                raise Failure('readonly_query_rejected_check_schema_fields_and_safe_view_names') from None

    def dispatch(self,request):
        if not isinstance(request,dict):raise Failure('invalid_request')
        op=request.get('op')
        if op=='catalog' and set(request)=={'op'}:return self.catalog()
        if op=='schema' and not set(request)-{'op','database','table'}:return self.schema(request.get('database'),request.get('table'))
        if op=='query' and not set(request)-{'op','databases','sql','parameters'}:return self.query(request.get('databases'),request.get('sql'),request.get('parameters'))
        raise Failure('unknown_readonly_operation')


def remote(request):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
        s.settimeout(20);s.connect(SOCKET)
        s.sendall(json.dumps(request).encode()+b'\n')
        with s.makefile('rb') as f:raw=f.readline(512*1024)
    value=json.loads(raw)
    if 'error' in value:raise Failure(value['error'])
    return value['result']


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        import resource
        resource.setrlimit(resource.RLIMIT_CPU,(15,15))
        resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
        self.request.settimeout(20)
        start=time.monotonic();op='invalid';ok=False
        try:
            raw=self.rfile.readline(20000)
            if not raw.endswith(b'\n'):raise Failure('request_too_large')
            request=json.loads(raw);op=request.get('op')
            response={'result':Reader().dispatch(request)};ok=True
        except Exception as exc:
            response={'error':str(exc) if isinstance(exc,Failure) else 'database_reader_'+type(exc).__name__}
        self.wfile.write(json.dumps(response,ensure_ascii=False).encode()+b'\n')
        print(json.dumps({'event':'ops_database_read','operation':op if op in ('catalog','schema','query') else 'invalid','ok':ok,'duration_ms':int((time.monotonic()-start)*1000)}),flush=True)


class Server(socketserver.ForkingMixIn,socketserver.UnixStreamServer):
    max_children=3


if __name__=='__main__':
    path=Path('/opt/hermes-ops/query-broker/reader.sock')
    path.parent.mkdir(exist_ok=True)
    os.chown(path.parent,0,10000);path.parent.chmod(0o750)
    path.unlink(missing_ok=True)
    with Server(str(path),Handler) as server:
        os.chown(path,0,10000);path.chmod(0o660)
        server.serve_forever()
