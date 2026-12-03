"""Fail-closed acceptance verdict; absence of evidence is never success."""
import json
from pathlib import Path

STATUSES={'PASS','FAIL','BLOCKED','NOT_RUN','N/A','BASELINE'}
CORE=['ENT-%02d'%i for i in range(1,11)]+['DOWNLOAD-free','DOWNLOAD-plus','DOWNLOAD-pro','MODEL-SWITCH','FILE-ISOLATION','PAGES','ADMIN','IDENTITY','OBS-01','CLEANUP']
FULL=['RESEARCH-CONTROLS','PERF','SEARCH-plus','SEARCH-pro','RESEARCH-plus','RESEARCH-pro','UPLOAD-free','UPLOAD-plus','UPLOAD-pro','IMAGE-plus','IMAGE-pro','POOL','PROXIES','QUOTAS','REFERRALS','BENEFITS','PRE','MOBILE-WEBKIT','REAL-MOBILE']+['LOCAL-'+s for s in ('BENEFITS','HISTORY','REFERRALS','POOL','PROXY','IMPORT','ANNOUNCEMENTS')]

def verdict(required,results):
    failures=[]
    for case in required:
        item=results.get(case)
        if not item:
            failures.append({'case':case,'status':'NOT_RUN'});continue
        status=item.get('status')
        if status not in STATUSES:raise ValueError('Unknown result status')
        if status=='N/A':
            if not item.get('basis'):failures.append({'case':case,'status':'INVALID_NA'})
            continue
        if status!='PASS' or not item.get('evidence'):
            failures.append({'case':case,'status':status if status!='PASS' else 'MISSING_EVIDENCE'})
        elif not Path(item['evidence']).is_file():
            failures.append({'case':case,'status':'MISSING_EVIDENCE'})
    return {'passed':not failures,'required':len(required),'failures':failures}

def write_report(out,required,results,run,version):
    result={'run':run,'version':version,'results':results,**verdict(required,results)}
    out=Path(out);out.mkdir(parents=True,exist_ok=True)
    (out/'summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    lines=[f'# 验收 {run}',f'版本：{version}',f'结论：{"通过" if result["passed"] else "未通过"}', '', '| 场景 | 状态 | 证据 |','|---|---|---|']
    for case in required:
        r=results.get(case,{'status':'NOT_RUN'})
        lines.append(f'| {case} | {r["status"]} | {r.get("evidence",r.get("reason","未执行"))} |')
    (out/'summary.md').write_text('\n'.join(lines)+'\n')
    return result
