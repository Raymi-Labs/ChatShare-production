#!/usr/bin/env python3
"""Read-only MCP tools over the existing management API. No production DB access."""
import http.cookiejar
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = 'https://chatshare.tv'
SOURCES = {
    'commercial-business': ('customers','orders','entitlements','products','payments','adjustments','migration','audit','business-audit'),
    'commercial-pool': ('accounts','inventory','health','slots','proxies','leases','access','tasks','imports','operations','logs','audit','legacy-audit'),
    'public-business': ('feedback','leases','queue','tasks','logs','audit','legacy-audit'),
    'public-pool': ('accounts','health','slots','proxies','imports','operations','audit','legacy-audit'),
}
TABLES = {s.replace('-','_')+'_'+r.replace('-','_'):(s,r) for s,rs in SOURCES.items() for r in rs}
PRIVATE = re.compile(r'password|secret|token|cookie|credential|csrf|proxy_url|entry_url|ticket|cipher',re.I)
FUNCTIONS = set('count sum total avg min max coalesce ifnull nullif abs round lower upper length substr substring instr replace trim ltrim rtrim like glob date datetime strftime julianday unixepoch printf format iif cast et_time utc_time'.split())
MAX_ROWS, MAX_REPLY = 10000, 96*1024
SNAPSHOT_PATH='/opt/shared/query.sqlite3'
SNAPSHOT_TABLES=frozenset(('commercial_pool_tasks','public_business_tasks','public_business_leases',
    'public_business_legacy_audit','public_pool_legacy_audit','commercial_pool_logs','public_business_logs'))
ET = ZoneInfo('America/New_York')


class Failure(Exception):
    pass


def now():
    return datetime.now(ET).isoformat(timespec='seconds')


def clean(value):
    if isinstance(value,dict):
        return {k:clean(v) for k,v in value.items() if not PRIVATE.search(k) and k not in ('actions','create_actions','_version')}
    if isinstance(value,list):
        return [clean(v) for v in value]
    if isinstance(value,str):
        value = re.sub(r'(?i)(bearer\s+)[^\s]+',r'\1[REDACTED]',value)
        value = re.sub(r'\b(?:sk-[A-Za-z0-9_-]{16,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\b','[REDACTED]',value)
        value = re.sub(r'(?i)((?:password|token|secret|cookie|api_key|密码|密钥)\s*[:=：]\s*)[^\s,;]+',r'\1[REDACTED]',value)
        value = re.sub(r'(https?|socks5h?)://[^/\s:@]+:[^/\s@]+@',r'\1://[REDACTED]@',value)
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


class API:
    def __init__(self, credentials='/opt/query-private/admin.json'):
        self.credentials = Path(credentials)
        self.opener = urllib.request.build_opener(NoRedirect(),urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.logged_in = False

    def _request(self,path,payload=None,csrf=''):
        allowed = path in ('/api/session','/api/auth/login','/api/manage/catalog')
        if not allowed:
            parsed = urllib.parse.urlsplit(path)
            parts = parsed.path.split('/')
            allowed = (len(parts)==6 and parts[:3]==['','api','manage'] and parts[4]=='data'
                       and parts[3] in SOURCES and parts[5] in SOURCES[parts[3]])
            if payload is not None: allowed = False
        if not allowed or (payload is not None and path!='/api/auth/login'):
            raise Failure('read_only_path_required')
        headers={'Accept':'application/json','User-Agent':'ChatShareOpsReadonly/1'}
        data=None
        if payload is not None:
            headers.update({'Content-Type':'application/json','Origin':BASE,'x-csrf-token':csrf})
            data=json.dumps(payload).encode()
        try:
            with self.opener.open(urllib.request.Request(BASE+path,data=data,headers=headers),timeout=15) as res:
                raw=res.read(4*1024*1024+1)
            if len(raw)>4*1024*1024: raise Failure('response_too_large')
            return json.loads(raw)
        except urllib.error.HTTPError as exc:
            raise Failure('management_http_'+str(exc.code)) from None
        except (OSError,ValueError):
            raise Failure('management_unavailable') from None

    def login(self):
        st=self.credentials.lstat()
        if self.credentials.is_symlink() or not self.credentials.is_file() or st.st_mode & 0o077:
            raise Failure('private_credentials_required')
        auth=json.loads(self.credentials.read_text())
        session=self._request('/api/session')
        result=self._request('/api/auth/login',{'email':auth['username'],'password':auth['password']},session['csrf_token'])
        if not result.get('user',{}).get('is_admin'):raise Failure('administrator_required')
        self.logged_in=True

    def get(self,path):
        if not self.logged_in:self.login()
        try:return self._request(path)
        except Failure as exc:
            if str(exc)!='management_http_401':raise
            self.logged_in=False
            self.login()
            return self._request(path)


def listing(api,table,query='',page=1):
    if table not in TABLES or not isinstance(query,str) or len(query)>200 or type(page)!=int or not 1<=page<=100000:
        raise Failure('invalid_table_query_or_page')
    source,resource=TABLES[table]
    value=api.get('/api/manage/'+source+'/data/'+resource+'?'+urllib.parse.urlencode(dict(q=query,page=page)))
    if (not isinstance(value,dict) or not isinstance(value.get('rows'),list)
        or type(value.get('total'))!=int or value.get('page')!=page or value.get('page_size')!=50):
        raise Failure('invalid_management_response')
    columns=value.get('columns',[])
    if not columns or any(not isinstance(c,str) or not re.fullmatch('[a-zA-Z_][a-zA-Z0-9_]*',c) or PRIVATE.search(c) for c in columns):
        raise Failure('unsafe_columns')
    value=clean(value)
    # Preserve a strict schema; never forward unadvertised row fields.
    value['rows']=[{k:v for k,v in row.items() if k in columns or k=='_id'} for row in value['rows']]
    return value


def analyze(api,specs,sql,parameters=None):
    if (not isinstance(specs,list) or not 1<=len(specs)<=6 or not isinstance(sql,str)
        or len(sql)>8000 or not re.match(r'^\s*(SELECT|WITH)\b',sql,re.I)
        or not isinstance(parameters or [],list) or len(parameters or [])>50):
        raise Failure('invalid_analysis')
    started=now()
    deadline=time.monotonic()+75
    sources=[]
    with closing(sqlite3.connect(':memory:',uri=True)) as db:
        attached=False
        for spec in specs:
            if not isinstance(spec,dict) or set(spec)-{'table','query'}:raise Failure('invalid_table_spec')
            table,query=spec.get('table'),spec.get('query','')
            if table not in TABLES or table in [s['table'] for s in sources]:raise Failure('invalid_or_duplicate_table')
            if not isinstance(query,str) or len(query)>200:raise Failure('invalid_query')
            if table in SNAPSHOT_TABLES:
                if not attached:
                    if not Path(SNAPSHOT_PATH).is_file():raise Failure('large_dataset_snapshot_unavailable')
                    db.execute('ATTACH DATABASE ? AS observed',('file:'+SNAPSHOT_PATH+'?mode=ro',))
                    attached=True
                meta=db.execute('SELECT generated_at,rows,columns_json FROM observed.snapshot_meta WHERE name=?',(table,)).fetchone()
                if not meta or not 0<=time.time()-meta[0]<=600:raise Failure('large_dataset_snapshot_stale')
                columns=json.loads(meta[2])
                if any(not re.fullmatch('[a-zA-Z_][a-zA-Z0-9_]*',c) or PRIVATE.search(c) for c in columns):raise Failure('unsafe_columns')
                literal="'"+query.lower().replace("'","''")+"'"
                where=(' WHERE '+' OR '.join('instr(lower(CAST("'+c+'" AS TEXT)),'+literal+')>0' for c in columns)) if query else ''
                db.execute('CREATE TEMP VIEW "'+table+'" AS SELECT '+','.join('"'+c+'"' for c in columns)+' FROM observed."'+table+'"'+where)
                total=db.execute('SELECT COUNT(*) FROM "'+table+'"').fetchone()[0]
                sources.append(dict(table=table,rows=total,query=query,generated_at=datetime.fromtimestamp(meta[0],ET).isoformat(),
                    window='latest_10000_events' if TABLES[table][1]=='logs' else 'all_matching_records',source='periodic_readonly_projection'))
                continue
            first=listing(api,table,query)
            total=first['total']
            if total>MAX_ROWS:raise Failure('analysis_scope_too_large_use_query_filter')
            columns=first['columns']
            db.execute('CREATE TABLE "'+table+'" ('+','.join('"'+c+'"' for c in columns)+')')
            seen=set()
            for page in range(1,max(1,(total+49)//50)+1):
                if time.monotonic()>deadline:raise Failure('analysis_deadline_exceeded')
                value=first if page==1 else listing(api,table,query,page)
                if value['total']!=total or value['columns']!=columns:raise Failure('data_changed_repeat_query')
                for row in value['rows']:
                    rid=row.get('_id')
                    if rid is None or rid in seen:raise Failure('data_changed_repeat_query')
                    seen.add(rid)
                    vals=[json.dumps(row.get(c),ensure_ascii=False) if isinstance(row.get(c),(dict,list)) else row.get(c) for c in columns]
                    db.execute('INSERT INTO "'+table+'" VALUES ('+','.join('?' for _ in columns)+')',vals)
            if len(seen)!=total:raise Failure('incomplete_pagination')
            sources.append(dict(table=table,rows=total,query=query,window='latest_10000_events' if TABLES[table][1]=='logs' else 'all_matching_records'))
        allowed={s['table'] for s in sources}
        def authorize(action,a,b,d,t):
            if action in (sqlite3.SQLITE_SELECT,sqlite3.SQLITE_RECURSIVE):return sqlite3.SQLITE_OK
            if action==sqlite3.SQLITE_READ and a in allowed:return sqlite3.SQLITE_OK
            if action==sqlite3.SQLITE_FUNCTION and (b or '').lower() in FUNCTIONS:return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        db.create_function('et_time',1,lambda v:datetime.fromtimestamp(float(v),ET).isoformat() if v is not None else None)
        db.create_function('utc_time',1,lambda v:datetime.fromtimestamp(float(v),ZoneInfo('UTC')).isoformat() if v is not None else None)
        db.commit()
        db.execute('PRAGMA query_only=ON')
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,128*1024)
        db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH,8000)
        end=time.monotonic()+3
        db.set_progress_handler(lambda:time.monotonic()>end,1000)
        db.set_authorizer(authorize)
        try:
            cur=db.execute(sql,parameters or [])
            rows=cur.fetchmany(101)
            result=dict(columns=[c[0] for c in cur.description],rows=[list(r) for r in rows[:100]],
                        truncated=len(rows)>100,sources=sources,started_at=started,completed_at=now(),
                        consistency='multi-request observation window; not a transactional snapshot')
        except sqlite3.Error:
            raise Failure('readonly_query_rejected_or_timed_out_check_columns') from None
    return clean(result)


def snapshot(path):
    try:
        with Path(path).open('rb') as f:raw=f.read(256*1024+1)
        if len(raw)>256*1024:raise Failure('snapshot_too_large')
        return clean(json.loads(raw))
    except (OSError,ValueError):raise Failure('snapshot_unavailable') from None


STRING={'type':'string'}
def schema(properties,required=()):
    return {'type':'object','properties':properties,'required':list(required),'additionalProperties':False}


TOOLS=[
 dict(name='list_databases',description='数据库目录 database catalog list databases tables schema SQL ops business mirror public. 深入业务明细时从这里开始，可查现行数据库全部保留数据，不限后台37类资源。',inputSchema=schema({})),
 dict(name='database_schema',description='Discover list tables columns indexes schema 数据库表字段索引外键。database 从 list_databases 选择；不传 table 返回表目录，传 table 返回该表的完整字段、索引和外键。query_table 是 SQL 可用的安全视图名称。秘密列标记不可读。',inputSchema=schema({'database':STRING,'table':STRING},('database',))),
 dict(name='query_database',description='Read-only SQL SELECT query database payment orders users latest payments 明细 查询 数据库。先 database_schema 看真实列；使用 database__table 安全视图，可 JOIN、筛选、聚合、json_extract。数据实时且涵盖数据库全部保留记录，不限最近10000条。最多200结果行/80KB，截断须用稳定排序分页，聚合对全部匹配记录计算。10秒超时须按时间或ID缩小条件。禁止秘密、写入、原库、文件和PRAGMA。et_time 转美东时间。',inputSchema=schema({'databases':{'type':'array','items':STRING,'minItems':1,'maxItems':6},'sql':STRING,'parameters':{'type':'array','items':{'type':['string','number','null']}}},('databases','sql'))),
 dict(name='catalog',description='列出两站全部可读表。先调用取得表名；金额 cents 是分，时间是 Unix 秒。查询真实最新数据用 query_records 或 analyze_records，不用旧日报猜测。',inputSchema=schema({})),
 dict(name='query_records',description='读取某表的字段与一页真实记录。支持关键字搜索，page 从 1 开始。返回 total 和 next_page。默认顺序不保证付款时间最新；最新付款必须 analyze_records 按 received_at 排序。',inputSchema=schema({'table':{'type':'string','enum':list(TABLES)},'query':STRING,'page':{'type':'integer','minimum':1}},('table',))),
 dict(name='analyze_records',description='只读 SELECT 支持筛选、JOIN、COUNT/SUM、排序。付款/客户等自动完整分页读实时 API，每表至多10000条；大型任务/席位/日志用固定非秘密字段快照，返回 generated_at，超过10分钟拒绝。先 query_records 确认列。tables 指明全部表；可选 query 限定输入记录。超限或分页变化明确失败，不返回不完整汇总。最多100结果行；继续用 SQL OFFSET。et_time(unix_seconds) 转美东。付款只统计 price_cents>0，按 received_at DESC。日志只有最近10000事件。',inputSchema=schema({'tables':{'type':'array','minItems':1,'maxItems':6,'items':schema({'table':{'type':'string','enum':list(TABLES)},'query':STRING},('table',))},'sql':STRING,'parameters':{'type':'array','items':{'type':['string','number','null']}}},('tables','sql'))),
 dict(name='get_ops_metrics',description='读取服务器与运营定时采集快照，含采集时间。服务/磁盘/备份快照可能滞后，不用于回答最新付款。',inputSchema=schema({'section':{'type':'string','enum':['all','orders','users','public','accounts','server','services']}})),
 dict(name='get_daily_report',description='读取指定日期的美东日报快照。无日期则最新；这是历史快照，不能称为实时数据。',inputSchema=schema({'day':STRING})),
]
for spec in TOOLS:spec['annotations']={'readOnlyHint':True,'destructiveHint':False,'idempotentHint':True,'openWorldHint':False}


def call(api,name,args):
    spec=next((t for t in TOOLS if t['name']==name),None)
    if not spec or not isinstance(args,dict) or set(args)-set(spec['inputSchema']['properties']):
        raise Failure('unknown_tool_or_argument')
    if name in ('list_databases','database_schema','query_database'):
        from database_reader import remote
        return remote({'op':{'list_databases':'catalog','database_schema':'schema','query_database':'query'}[name],**args})
    if name=='catalog':
        remote=api.get('/api/manage/catalog')
        available={(s['id'],r['id']) for s in remote['sources'] if s['configured'] for r in s['resources']}
        return dict(now=now(),timezone='America/New_York',tables=[dict(table=t,source=s,resource=r,available=(s,r) in available) for t,(s,r) in TABLES.items()],admin_url=BASE+'/manage')
    if name=='query_records':
        value=listing(api,args.get('table'),args.get('query',''),args.get('page',1))
        value.update(observed_at=now(),next_page=value['page']+1 if value['page']*50<value['total'] else None,
                     window='latest_10000_events' if TABLES[args['table']][1]=='logs' else 'matching_records')
        return value
    if name=='analyze_records':return analyze(api,args.get('tables'),args.get('sql'),args.get('parameters'))
    if name=='get_ops_metrics':
        section=args.get('section','all')
        if section not in ('all','orders','users','public','accounts','server','services'):raise Failure('invalid_section')
        data=snapshot('/opt/shared/metrics.json')
        services=snapshot('/opt/shared/services.json')
        if section=='services':return services
        if section=='all':return dict(metrics=data,services=services,queried_at=now())
        return dict(generated_at=data.get('generated_at'),section=section,data=data.get(section),queried_at=now())
    root=Path('/opt/shared/reports')
    day=args.get('day','')
    if not day:
        days=sorted(p.stem for p in root.glob('????-??-??.json'))
        day=days[-1] if days else 'preview'
    elif not re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}',day):raise Failure('invalid_day')
    p=root/(day+'.json')
    if p.is_symlink():raise Failure('invalid_report')
    data=snapshot(p)
    data.pop('subjects',None)
    return dict(snapshot=data,historical=True,url=BASE+'/manage/ops-report'+('/'+day if day!='preview' else ''))


def serve(api=None):
    api=api or API()
    for line in sys.stdin:
        if len(line)>16000:continue
        try:
            message=json.loads(line)
            mid=message.get('id')
            if mid is None:continue
            method=message.get('method')
            if method=='initialize':
                result=dict(protocolVersion=message.get('params',{}).get('protocolVersion','2024-11-05'),
                    capabilities={'tools':{}},serverInfo=dict(name='ops',version='3.0'))
            elif method=='tools/list':result={'tools':TOOLS}
            elif method=='ping':result={}
            elif method=='tools/call':
                params=message.get('params') or {}
                start=time.monotonic()
                try:
                    result=call(api,params.get('name'),params.get('arguments') or {})
                    raw=json.dumps(result,ensure_ascii=False)
                    if len(raw.encode())>MAX_REPLY:raise Failure('result_too_large_narrow_query')
                    result={'content':[{'type':'text','text':raw}]}
                except Exception as exc:
                    code=str(exc) if isinstance(exc,Failure) else 'query_failed_'+type(exc).__name__
                    result={'content':[{'type':'text','text':code}],'isError':True}
                print(json.dumps(dict(event='ops_readonly_query',tool=params.get('name') if params.get('name') in {t['name'] for t in TOOLS} else 'unknown',
                    ok=not result.get('isError',False),duration_ms=int((time.monotonic()-start)*1000))),file=sys.stderr,flush=True)
            else:
                print(json.dumps(dict(jsonrpc='2.0',id=mid,error=dict(code=-32601,message='method not found'))),flush=True)
                continue
            print(json.dumps(dict(jsonrpc='2.0',id=mid,result=result),ensure_ascii=False),flush=True)
        except (ValueError,TypeError,AttributeError):
            continue


if __name__=='__main__':serve()
