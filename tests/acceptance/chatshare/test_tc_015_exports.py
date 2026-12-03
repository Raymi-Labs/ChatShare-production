"""TC-015 focused usage exports: same query scope, filters and durable facts.

This increment excludes billing exports and funnels. It reuses the real HTTP /
SQLite fixture from TC-014, never mocks the protected usage or audit functions.
"""
import pytest

from test_tc_014_usage_details import run_case

EXPORTS = r'''
async def download(c,name='trial',params=None,path='/usage/export.csv'):
 assert any(getattr(route,'path',None)==path for route in app.app.routes), 'Usage export route absent: '+path
 r=await c.get(SITE+path,headers=cookies(name),params=params or {})
 assert r.status_code==200,(r.status_code,r.text[:400])
 assert 'text/csv' in r.headers.get('content-type','')
 assert 'attachment' in r.headers.get('content-disposition','')
 private_absent(r.text)
 rows=list(csv.DictReader(io.StringIO(r.text.lstrip('\ufeff'))))
 return r,rows

async def run(case,c):
 if case=='filtered_export':
  four_states()
  task('foreign-success','success',name='other')
  filters={'generation_kind':'research','outcome':'processing','since':NOW,'until':NOW+1}
  value=await data(c,params=filters)
  response,rows=await download(c,params=filters)
  assert [r['request_id'] for r in rows]==[r['request_id'] for r in value['records']]==['trial-research']
  assert set(rows[0])=={'request_id','generation_kind','outcome','trial_charge','occurred_at'}
  assert rows[0]['generation_kind']=='research' and rows[0]['outcome']=='processing'
  assert int(rows[0]['trial_charge'])==0 and int(rows[0]['occurred_at'])==NOW
  for params in ({'email':USERS['other'][0]},{'user_id':store.get_user_auth(USERS['other'][0])['user_id']}):
   r=await c.get(SITE+'/usage/export.csv',headers=cookies('trial'),params=params)
   assert r.status_code in (200,400,403)
   assert 'foreign-success' not in r.text
  assert (await c.get(SITE+'/usage/export.csv',headers=cookies(None))).status_code in (401,403)
  return
 if case=='csv_formulas':
  ids=['=HYPERLINK("https://evil.test")','+1+1','-1+1','@SUM(1,1)']
  for request_id in ids: task(request_id,'failed')
  value=await data(c)
  assert {r['request_id'] for r in value['records']}==set(ids)
  _,rows=await download(c)
  assert len(rows)==len(ids)
  assert {r['request_id'] for r in rows}=={"'"+request_id for request_id in ids}
  for row in rows:
   for cell in row.values(): assert not cell.lstrip().startswith(('=','+','-','@'))
  return
 if case=='empty_legacy':
  r,rows=await download(c)
  assert rows==[] and 'request_id' in r.text
  store.add_usage_event(USERS['trial'][1],TOKEN,'conversation')
  value=await data(c)
  assert value['legacy_summary'] and value['records']==[]
  _,rows=await download(c)
  assert rows==[], 'legacy aggregate must not turn into made-up request CSV'
  return
 if case=='admin_scope_audit':
  task('owner-row','success')
  task('foreign-row','success',name='other')
  for name in (None,'trial'):
   for path in ('/admin/api/usage','/admin/api/usage/export.csv'):
    assert (await c.get(SITE+path,headers=cookies(name))).status_code in (401,403)
  filters={'request_id':'foreign-row'}
  value=await data(c,'admin',filters,'/admin/api/usage')
  assert [r['request_id'] for r in value['records']]==['foreign-row']
  before=[e for e in audit.recent() if e['action']=='usage.export']
  _,rows=await download(c,'admin',filters,'/admin/api/usage/export.csv')
  assert [r['request_id'] for r in rows]==['foreign-row']
  events=[e for e in audit.recent() if e['action']=='usage.export']
  assert len(events)==len(before)+1
  assert events[0]['ok'] and events[0]['actor']
  count=events[0]['detail'].get('count')
  assert type(count) in (int,str) and str(count)=='1'
  assert events[0]['detail']['source']=='admin'
  private_absent(events)
  assert 'test-admin-password' not in json.dumps(events)
  return
 if case=='audit_failure':
  await data(c,'admin',path='/admin/api/usage')
  task('audit-row','success')
  # Initialize the audit schema through its real writer, then fail the actual
  # SQLite INSERT. No replacement of audit.record or usage producer/query.
  audit.record('acceptance.control',detail={'source':'test'})
  original=audit._connect
  def connect(*args,**kwargs):
   conn=original(*args,**kwargs)
   conn.set_authorizer(lambda action,*rest:sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_INSERT else sqlite3.SQLITE_OK)
   return conn
  audit._connect=connect
  try:
   r=await c.get(SITE+'/admin/api/usage/export.csv',headers=cookies('admin'))
  finally: audit._connect=original
  assert r.status_code>=500
  assert 'text/csv' not in r.headers.get('content-type','')
  assert not any(e['action']=='usage.export' and e['ok'] for e in audit.recent())
  return
 if case=='export_read_failure':
  task('real-row','success')
  await data(c)
  with deny_reads():
   for name,path in (('trial','/usage/export.csv'),('admin','/admin/api/usage/export.csv')):
    r=await c.get(SITE+path,headers=cookies(name))
    assert r.status_code>=500
    assert 'text/csv' not in r.headers.get('content-type','')
  return
 if case=='paid_export':
  await paid_turn(c)
  usage.flush_usage()
  value=await data(c,'paid')
  _,rows=await download(c,'paid')
  assert len(rows)==1
  assert rows[0]['request_id']==value['records'][0]['request_id']
  assert int(rows[0]['trial_charge'])==0 and rows[0]['outcome']=='success'
  return
 raise AssertionError('unknown export case '+case)
'''


@pytest.mark.parametrize('case', ['filtered_export', 'csv_formulas', 'empty_legacy',
                                'admin_scope_audit', 'audit_failure', 'export_read_failure', 'paid_export'])
def test_tc_015_usage_exports(tmp_path, case):
    run_case(tmp_path, case, EXPORTS)
