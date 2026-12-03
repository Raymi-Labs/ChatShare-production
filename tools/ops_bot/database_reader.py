"""Host-only SQL reader. Agents see protected views, never raw databases or paths."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import sqlite3
import sys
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
WORK_SNAPSHOT=re.compile(r'(?:primary|secondary) used_percent=(?:100|[0-9]{1,2}) reset_at=[0-9]{1,12}')
SIDEBAR_SUMMARY=re.compile(r'offset [0-9]{1,9} limit [0-9]{1,3} chat_only [01] owned [0-9]+ '
                           r'visible [0-9]+ returned [0-9]+ without_title [0-9]+ source_status [0-9]{3}')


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

    def support_case(self, key, hours=72):
        """Fixed, bounded projections. Never return free text or credential fields."""
        if (not isinstance(key,str) or type(hours) is not int or not 1<=hours<=336
                or len(key)>254):
            raise Failure('invalid_support_lookup')
        key=key.strip()
        email=bool(re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',key))
        if not email and not re.fullmatch(r'[A-Za-z0-9_-]{6,128}',key):
            raise Failure('invalid_support_lookup')
        current=int(time.time())
        since=current-hours*3600
        deadline=time.monotonic()+8
        sources={}

        def read(source, name, sql, params, limit=24):
            if time.monotonic()>deadline:
                sources[name]={'status':'query_timeout','rows':[]}
                return []
            try:
                with closing(sqlite3.connect('file:'+self.paths[source]+'?mode=ro',uri=True,timeout=.5)) as db:
                    db.row_factory=sqlite3.Row
                    db.execute('PRAGMA query_only=ON')
                    db.set_progress_handler(lambda:time.monotonic()>deadline,1000)
                    rows=[dict(row) for row in db.execute(sql+' LIMIT ?',(*params,limit+1))]
                sources[name]={'status':'matched' if rows else 'no_match_in_scope',
                               'truncated':len(rows)>limit,'rows':rows[:limit]}
                return rows[:limit]
            except (KeyError,sqlite3.Error) as exc:
                status='query_timeout' if 'interrupt' in str(exc) else 'unavailable'
                sources[name]={'status':status,'rows':[]}
                return []

        order_fields=('o.id AS order_id,o.reservation_id,o.user_id,o.product_id,o.tier,o.pool_policy,o.price_cents,'
                      'o.status,o.paid_at,o.activated_at,o.expires_at,o.grant_id,o.error_code,'
                      'p.received_at AS payment_received_at,p.price_cents AS payment_cents')
        customer=read('commercial_business','customer',
                      'SELECT id FROM users WHERE email=?', (key.lower(),),1) if email else []
        subjects=[r['id'] for r in customer]
        orders=[]
        if subjects or not email:
            orders=read('commercial_business','orders',
                'SELECT '+order_fields+' FROM orders o LEFT JOIN payment_events p ON p.order_id=o.id WHERE '
                + ('o.user_id=? ORDER BY o.created_at DESC,o.id DESC' if email else
                   'o.id=? OR p.provider_txn=? OR o.grant_id=? ORDER BY o.created_at DESC,o.id DESC'),
                (subjects[0],) if email else (key,key,key))
        if not subjects and orders:
            subjects=sorted({r['user_id'] for r in orders})
        reservation_ids=sorted({r['reservation_id'] for r in orders if r['reservation_id']})
        selection_keys=reservation_ids+([key] if not email else [])
        if selection_keys:
            read('commercial_pool', 'commercial_selections',
                 "SELECT CASE WHEN action NOT GLOB '*_refused' THEN target END AS reservation_id,"
                 "CASE WHEN action GLOB '*_refused' THEN target END AS request_id,action,created_at,"
                 "json_extract(detail,'$.account') AS account_id,json_extract(detail,'$.slot') AS slot_id,"
                 "json_extract(detail,'$.reason') AS reason,json_extract(detail,'$.policy') AS pool_policy,"
                 "json_extract(detail,'$.commercial_or_retained') AS commercial_or_retained,"
                 "json_extract(detail,'$.public') AS public,json_extract(detail,'$.reserved') AS reserved "
                 "FROM audit_events WHERE target IN ("+','.join('?' for _ in selection_keys)+") "
                 "AND action IN ('commerce.selection.reserve','commerce.selection.activate',"
                 "'commerce.selection.reserve_refused','commerce.selection.activate_refused') "
                 "AND json_valid(detail) ORDER BY created_at DESC,id DESC",selection_keys,80)
        if not email:
            read('public','public_feedback',
                 'SELECT id,status,created_at,updated_at FROM pb_feedback WHERE id=?',(key,),1)
        grants=sorted({r['grant_id'] for r in orders if r['grant_id']})
        if subjects:
            entitlements=read('commercial_business','entitlements',
                'SELECT id AS entitlement_id,user_id,grant_id,tier,pool_policy,account_alias,status,expires_at,updated_at '
                'FROM entitlements WHERE user_id IN ('+','.join('?' for _ in subjects)+') '
                'ORDER BY updated_at DESC,id DESC',subjects)
            grants=sorted(set(grants)|{r['grant_id'] for r in entitlements}) if email else grants

        lease_fields=('l.lease_id,l.account_id,l.tier,l.created_at,l.activity_at,l.released_at,'
                      "l.release_reason,'pb-'||l.owner_id AS seat")
        account=key.lower() if not email and re.fullmatch(
            r'(?:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})',key,re.I) else None
        if not email:
            # Public seats borrowed from commercial capacity live in the
            # shared allocator ledger, not in the commercial grant table.
            where='account_id=?' if account else '(lease_id=? OR request_id=?)'
            read('commercial_pool','public_borrowed_leases',
                 'SELECT lease_id,request_id,account_id,seat,created_at,expires_at,released_at,release_reason '
                 "FROM pool_leases WHERE site='public' AND "+where
                 +' ORDER BY created_at DESC,lease_id DESC',(account,) if account else (key,key))
        public_filters=[];public_args=[]
        commercial_filters=[];commercial_args=[]
        if grants:
            commercial_filters.append('l.lease_id IN ('+','.join('?' for _ in grants)+')')
            commercial_args.extend(grants)
        if subjects:
            public_filters.append('l.visitor_hash IN (SELECT visitor_hash FROM pb_signin_accounts WHERE subject IN ('
                                  +','.join('?' for _ in subjects)+'))')
            public_args.extend(subjects)
        if not email:
            for filters,args in ((public_filters,public_args),(commercial_filters,commercial_args)):
                filters.append('l.lease_id=?');args.append(key)
                if account:filters.append('l.account_id=?');args.append(account)
            public_filters.append('l.visitor_hash=(SELECT visitor_hash FROM pb_feedback WHERE id=?)')
            public_args.append(key)
        for source,filters,args in (('commercial_pool',commercial_filters,commercial_args),
                                    ('public',public_filters,public_args)):
            if filters:
                extra=(", l.expires_at, CASE WHEN g.grant_id IS NOT NULL THEN 'commercial' "
                       "WHEN a.grant_id IS NOT NULL THEN 'independent' ELSE 'unclassified' END AS lease_source"
                       if source=='commercial_pool' else ", 'public' AS lease_source")
                joins=(' LEFT JOIN commerce_grants g ON g.grant_id=l.lease_id '
                       'LEFT JOIN access_grants a ON a.grant_id=l.lease_id' if source=='commercial_pool' else '')
                leases=read(source,source+'_leases','SELECT '+lease_fields+extra+' FROM pb_leases l'+joins
                    +' WHERE '+' OR '.join(filters)+' ORDER BY l.created_at DESC,l.lease_id DESC',args,12)
            else:
                leases=[]
                sources[source+'_leases']={'status':'no_join_key','rows':[]}
            if leases:
                lease_ids=[r['lease_id'] for r in leases]
                read(source,source+'_tasks',
                     'SELECT lease_id,kind,state,started_at,finished_at FROM pb_tasks WHERE lease_id IN ('
                     +','.join('?' for _ in lease_ids)+') AND started_at>=? ORDER BY started_at DESC,task_id DESC',
                     (*lease_ids,since))
            filters=[];args=[]
            # Never broaden an email lookup to the whole shared account.
            for lease in leases:
                start=max(since,lease['created_at'])
                end=min(value for value in (current,lease['released_at'],lease.get('expires_at'))
                        if value is not None)
                if end>=start:
                    filters.append('(account_id=? AND at BETWEEN ? AND ? AND seat=?)')
                    args.extend((lease['account_id'],start,end,lease['seat']))
            if not email:
                filters.extend(('request_id=?','trace_id=?'));args.extend((key,key))
                if account:filters.append('(account_id=? AND at>=?)');args.extend((account,since))
            name=source+'_events'
            if filters:
                logs='commercial_logs' if source=='commercial_pool' else 'public_logs'
                # Expose only whitelisted route families; no resource IDs or paths.
                rows=read(logs,name,
                    "SELECT at,request_id,trace_id,source,category,event,ok,status,upstream_status,"
                    "duration_ms,error_class,account_id,seat,slot_id,method,"
                    "CASE WHEN path GLOB '*backend-api/wham/usage*' THEN 'work_quota'"
                    " WHEN path GLOB '*backend-api/wham/*' THEN 'work_api'"
                    " WHEN path GLOB '*backend-api/conversation/init' THEN 'conversation_init'"
                    " WHEN method='GET' AND (path GLOB '*backend-api/conversation/*' OR path GLOB '*backend-api/conversations/*') THEN 'conversation_detail'"
                    " WHEN path GLOB '*backend-api/conversation' OR path GLOB '*backend-api/f/conversation' THEN 'conversation_send'"
                    " WHEN path GLOB '*backend-api/files*' THEN 'files' ELSE 'other' END AS route_family,"
                    "CASE WHEN event='work.quota_snapshot' THEN detail ELSE NULL END AS quota_snapshot,"
                    "CASE WHEN event='history.sidebar_projection' THEN detail ELSE NULL END AS sidebar_summary "
                    "FROM log_events WHERE "+' OR '.join(filters)+' ORDER BY at DESC,id DESC',args,48)
                for row in rows:
                    raw=row['quota_snapshot']
                    row['quota_snapshot']=raw if WORK_SNAPSHOT.fullmatch(raw or '') else None
                    raw=row['sidebar_summary']
                    row['sidebar_summary']=raw if SIDEBAR_SUMMARY.fullmatch(raw or '') else None
                if sources[name]['status'] in ('matched','no_match_in_scope'):
                    read(logs,source+'_retention',
                         'SELECT (SELECT at FROM log_events ORDER BY at,id LIMIT 1) AS oldest_at,'
                         '(SELECT at FROM log_events ORDER BY at DESC,id DESC LIMIT 1) AS newest_at',(),1)
                if account and source=='commercial_pool':
                    snapshots=read(logs,'account_work_quota',
                        'SELECT at,request_id,account_id,detail AS snapshot FROM log_events '
                        "WHERE account_id=? AND at>=? AND event='work.quota_snapshot' ORDER BY at DESC,id DESC",
                        (account,since),24)
                    for row in snapshots:
                        if not WORK_SNAPSHOT.fullmatch(row['snapshot'] or ''):
                            row['snapshot']=None
                traces=sorted({r['trace_id'] for r in rows if r['trace_id']})
                if traces:
                    read(logs,source+'_spans',
                         'SELECT at,trace_id,seq,hop,phase,status,duration_ms,error_class FROM log_spans '
                         'WHERE trace_id IN ('+','.join('?' for _ in traces)+') ORDER BY at DESC,seq DESC',traces,32)
            else:
                sources[name]={'status':'no_join_key_or_recent_lease','rows':[]}
        if account:
            ref=hashlib.sha256(account.encode('ascii')).hexdigest()[:24]
            for site in ('commercial','public'):
                read(site+'_logs',site+'_conversation_requests',
                     "SELECT at,request_id,trace_id,account_id,slot_id,seat,status,upstream_status,error_class,"
                     "CASE WHEN substr(detail,-68)=? THEN 'conversation_page' ELSE 'conversation_detail' END AS route_family "
                     "FROM log_events WHERE at>=? AND method='GET' AND source='mirror' AND event='http.response' "
                     "AND (substr(detail,-68)=? OR substr(detail,-70)=?) ORDER BY at DESC,id DESC",
                     ('; route conversation_page; conversation_ref '+ref, since,
                      '; route conversation_page; conversation_ref '+ref,
                      '; route conversation_detail; conversation_ref '+ref),32)
        return {'kind':'email' if email else 'identifier','observed_at':current,
                'identity_event_window_start':since,'sources':sources,
                'scope':'Retained records only. Exact request/trace IDs ignore the identity window. '
                        'Retention bounds do not prove continuous collection. Chat traffic does not prove Work debit. '
                        'A quota snapshot is account-level, not debit attribution.'}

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
        if op=='support_case' and not set(request)-{'op','key','hours'}:return self.support_case(request.get('key'),request.get('hours',72))
        raise Failure('unknown_readonly_operation')


def remote(request):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
        s.settimeout(20);s.connect(SOCKET)
        s.sendall(json.dumps(request).encode()+b'\n')
        with s.makefile('rb') as f:raw=f.readline(512*1024)
    value=json.loads(raw)
    if 'error' in value:raise Failure(value['error'])
    return value['result']


def case_only(reader, request):
    if (not isinstance(request,dict) or request.get('op')!='support_case'
            or set(request)-{'op','key','hours'}):
        raise Failure('unknown_readonly_operation')
    return reader.support_case(request.get('key'),request.get('hours',72))


class Handler(socketserver.StreamRequestHandler):
    def dispatch(self, request):
        return Reader().dispatch(request)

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
            response={'result':self.dispatch(request)};ok=True
        except Exception as exc:
            response={'error':str(exc) if isinstance(exc,Failure) else 'database_reader_'+type(exc).__name__}
        self.wfile.write(json.dumps(response,ensure_ascii=False).encode()+b'\n')
        print(json.dumps({'event':'ops_database_read','operation':op if op in ('catalog','schema','query','support_case') else 'invalid','ok':ok,'duration_ms':int((time.monotonic()-start)*1000)}),flush=True)


class Server(socketserver.ForkingMixIn,socketserver.UnixStreamServer):
    max_children=3


class CaseHandler(Handler):
    def dispatch(self, request):
        return case_only(Reader(),request)


if __name__=='__main__':
    if sys.argv[1:]==['--admin-case-only']:
        path=Path('/opt/chatshare-admin-case/reader.sock')
        group,handler=10001,CaseHandler
    elif not sys.argv[1:]:
        path=Path('/opt/hermes-ops/query-broker/reader.sock')
        group,handler=10000,Handler
    else:
        raise SystemExit('unknown broker mode')
    path.parent.mkdir(exist_ok=True)
    os.chown(path.parent,0,group);path.parent.chmod(0o750)
    path.unlink(missing_ok=True)
    with Server(str(path),handler) as server:
        os.chown(path,0,group);path.chmod(0o660)
        server.serve_forever()
