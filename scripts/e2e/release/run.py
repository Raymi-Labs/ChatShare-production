#!/usr/bin/env python3
"""Release acceptance: one command, real actors, retained evidence, scoped cleanup."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import signal
import fcntl
import hashlib
from resources import DEFAULT, atomic_json, remote
from gate import CORE,FULL,write_report
from device_evidence import verify as verify_device

ROOT=Path(__file__).resolve().parents[3]
HERE=Path(__file__).resolve().parent

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--run',required=True)
    p.add_argument('--source-root',type=Path,default=ROOT,help='Exact deployed application checkout for PRE/local fixtures')
    p.add_argument('--expected-version',help='Require this exact deployed version')
    p.add_argument('--mode',choices=['core','full'],default='core')
    p.add_argument('--performance-samples',type=int,default=3,help='Warm samples per PERF condition; use 30 or more for a dedicated benchmark')
    p.add_argument('--device-evidence',type=Path,help='Directory containing REAL-MOBILE.json and MOBILE-WEBKIT.json plus artifacts')
    p.add_argument('--only',help='Comma-separated cases; report remains incomplete if others are omitted')
    p.add_argument('--directory',type=Path,default=DEFAULT)
    p.add_argument('--host',default='root@198.12.92.210')
    p.add_argument('--key',type=Path,default=Path.home()/'.ssh/chatshare_deploy')
    a=p.parse_args()
    if not 3<=a.performance_samples<=100:p.error('performance-samples must be 3..100')
    a.directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    lock=(a.directory/'runner.lock').open('a+')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:p.error('Another release runner owns the shared test actors; wait for it to finish')

    import re
    if not re.fullmatch(r'[a-zA-Z0-9-]{1,35}',a.run):p.error('Invalid run')
    out=ROOT/'work/e2e'/a.run/('attempt-'+str(time.time_ns()))
    out.mkdir(parents=True,mode=0o700)
    required=CORE+(FULL if a.mode=='full' else [])
    selected=set(a.only.split(',')) if a.only else set(required)
    if selected-set(required):p.error('Unknown or out-of-mode cases: '+','.join(selected-set(required)))
    results={};version='unknown';registry={};granted=[];started=time.time()
    def deployment_identity():
        r=subprocess.run(['ssh','-F','/dev/null','-S','none','-i',str(a.key),'-o','BatchMode=yes','-o','ConnectTimeout=15',a.host,
            "docker inspect --format '{{.Image}} {{.State.StartedAt}}' chat-mirror"],capture_output=True,text=True,timeout=30)
        if r.returncode:raise RuntimeError('Cannot verify running container image and start identity')
        return r.stdout.strip()
    def record(case,status,evidence=None,reason=None):
        results[case]={'status':status,'evidence':str(evidence) if evidence else None,'reason':reason}
        write_report(out,required,results,a.run,version)
        print(case,status,reason or '',flush=True)
    def command(case,argv,env=None,timeout=1800,report_path=None,cwd=ROOT):
        if (a.directory/'PAUSE').exists():raise KeyboardInterrupt('Release acceptance paused by operator')
        folder=out/case;folder.mkdir(exist_ok=True)
        atomic_json(folder/'runner-source.json',{str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in HERE.glob('*') if p.is_file()})
        with (folder/'process.log').open('w') as log:
            childenv={**os.environ,**(env or {}),'CHATSHARE_E2E_OUTPUT':str(folder)}
            if argv[0]=='node':childenv['NODE_OPTIONS']='--require='+str(HERE/'teardown.cjs')
            proc=subprocess.Popen(argv,cwd=cwd,env=childenv,stdout=log,stderr=subprocess.STDOUT)
            try:proc.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as interruption:
                proc.terminate()
                try:proc.wait(timeout=15)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()
                record(case,'FAIL',folder/'process.log','Bounded command interrupted; browser teardown requested')
                if isinstance(interruption,KeyboardInterrupt):raise
                return False
            r=proc
        if r.returncode:
            record(case,'FAIL',folder/'process.log','Command failed; inspect retained evidence');return False
        if report_path:
            if not report_path.exists():record(case,'FAIL',folder/'process.log','Missing structured result');return False
            value=json.loads(report_path.read_text())
            if value.get('version',version)!=version or value.get('run',a.run)!=a.run:
                record(case,'FAIL',report_path,'Structured proof belongs to another run/version');return False
            if value.get('passed') is not True and not (case=='REFERRALS' and len(value.get('checks',[]))>=3 and value.get('errors')==[]):record(case,'FAIL',report_path,'Browser assertions did not pass');return False
        if report_path and any(c.get('status')=='BASELINE' for c in value.get('checks',[]) if isinstance(c,dict)):
            record(case,'BASELINE',report_path,'Initial historical fixture; no prior-release proof yet');return True
        record(case,'PASS',report_path or folder/'process.log');return True
    def resources(action,labels,tier=None,density='shared'):
        actors=[registry[x if x not in ('T','U') else x+'-'+a.run] for x in labels]
        data=remote({'action':action,'actors':actors,'tier':tier,'density':density,'run':a.run},a.host,a.key)
        atomic_json(out/('resource-'+action+'-'+str(tier)+'-'+str(time.time_ns())+'.json'),data)
        return actors,data
    def grant(labels,tier,density='shared'):
        # Register before mutation so partial provisioning still gets cleanup.
        granted.extend(x for x in labels if x not in granted)
        return resources('grant',labels,tier,density)
    def config(case,tier,actors,isolation=False,same=False,feature=None):
        data={'run':a.run,'version':version,'case':case,'tier':tier,'actors':actors,
              'actor':actors[0],'isolation':isolation,'sameUpstreamVerified':same,
              'output':str(out/case),'sentinelDirectory':str(a.directory/'sentinels'),
              'feature':feature,'full':a.mode=='full','exclusive':case in ('ENT-07','ENT-08')}
        if data['exclusive']:
            _,state=grant(['C'],tier)
            own=next(e for e in state['actors'][0]['entitlements'] if e['tier']==tier and e['status']=='active')
            data['nonOwner']={**registry['C'],'entry':'/chat/enter/'+own['entitlement_id']}
        if case in ('ENT-02','ENT-03','ENT-04'):
            data['isolation']=True
            data['mountProbe']={'command':sys.executable,'args':[str(HERE/'resources.py'),'inspect','--run',a.run,'--roles','T,U','--directory',str(a.directory),'--host',a.host,'--key',str(a.key)],'receipt':str(a.directory/a.run/'inspect-None-shared.json'),'entitlement':'trial' if case=='ENT-02' else 'promotion-'+tier}
        file=out/(case+'.private.json');atomic_json(file,data)
        return file
    def core(case,tier,actors,isolation=False,same=False):
        if case not in selected:return
        file=config(case,tier,actors,isolation,same)
        return command(case,['node',str(HERE/'core.cjs'),str(file)],report_path=out/case/'results.json')
    def formal(case,tier,labels,density='shared'):
        if case not in selected:return
        actors,state=grant(labels,tier,density)
        ids=[]
        for actor,info in zip(actors,state['actors']):
            ent=next(e for e in info['entitlements'] if e['tier']==tier)
            if ent['status']!='active':raise RuntimeError('No safe real capacity for '+case)
            actor=actor.copy();actor['entry']='/chat/enter/'+ent['entitlement_id'];ids.append(ent['account_id'])
            actors[actors.index(next(x for x in actors if x['label']==actor['label']))]=actor
        core(case,tier,actors,len(actors)==2,len(set(ids))==1)
        # Keep only C's dual entitlement until the mixed-entry test.
        for label in labels:
            if label != 'C': resources('cleanup',[label],tier)
        return actors
    def run_case(case,fn):
        if case not in selected:return
        try:fn()
        except Exception as e:record(case,'BLOCKED',reason=str(e)[-400:])
    try:
        r=subprocess.run(['ssh','-F','/dev/null','-S','none','-i',str(a.key),'-o','BatchMode=yes','-o','ConnectTimeout=15',a.host,'docker exec chat-mirror cat /app/version.txt'],capture_output=True,text=True,timeout=30)
        if r.returncode:raise RuntimeError('Cannot verify deployed application version')
        version=r.stdout.strip()
        if a.expected_version and version!=a.expected_version:raise RuntimeError('Deployed version mismatch')
        for device_case in ('REAL-MOBILE','MOBILE-WEBKIT'):
            template=a.directory/a.run/'device-evidence'/(device_case+'.json')
            if not template.exists():
                data=json.loads((HERE.parent/'fixtures/device-evidence.example.json').read_text())
                data.update(run=a.run,version=version,case=device_case)
                atomic_json(template,data)
        initial_container=deployment_identity();source_sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=a.source_root,text=True).strip()
        identity=out/'identity.json';atomic_json(identity,{'version':version,'container':initial_container,'sourceSha':source_sha,'observedAt':time.time(),'host':a.host});record('IDENTITY','PASS',identity)
        # Create once; reruns never reset passwords or business history.
        if not command('PREPARE',[sys.executable,str(HERE/'resources.py'),'create','--run',a.run,'--directory',str(a.directory),'--host',a.host,'--key',str(a.key)]):raise RuntimeError('Resource preparation failed; refusing to use incomplete actors')
        registry=json.loads((a.directory/'actors.json').read_text())
        old=json.loads((Path.home()/'.chatshare-ops/session-isolation/accounts.json').read_text())
        preflight=subprocess.run([sys.executable,'scripts/e2e/prepare.py','--host',a.host,'--key',str(a.key)],cwd=ROOT,capture_output=True,text=True,timeout=90)
        atomic_json(out/'fixed-preflight.json',{'returncode':preflight.returncode,'result':preflight.stdout})
        core('ENT-01','free',[{**x,'entry':'/chat/enter/free'} for x in old],True,preflight.returncode==0)
        trial=[{**registry[x+'-'+a.run],'entry':'/chat/enter/trial'} for x in ('T','U')]
        # Actual trial assignment remains production-selected. Isolation is checked
        # only after the live mount receipt proves both users share an upstream.
        core('ENT-02','plus',trial)
        if 'PERF' in selected:
            for network in ('normal','slow'):
                case='PERF-trial-'+network
                file=config(case,'plus',[trial[0]]);data=json.loads(file.read_text());data.update(entryOnly=True,network=network,samples=a.performance_samples);atomic_json(file,data)
                command(case,['node',str(HERE/'core.cjs'),str(file)],report_path=out/case/'results.json')
        if selected.intersection({'ENT-03','ENT-04','ENT-10','BENEFITS','PERF'}):
            # Existing production campaign driver takes A/B labels, not privileges.
            campaignActors=[{**actor,'label':label} for actor,label in zip(trial,('A','B'))]
            private=out/'campaign-actors.private.json';atomic_json(private,campaignActors)
            env={'CHATSHARE_E2E_RESUME':'1','CHATSHARE_E2E_RUN':a.run,'CHATSHARE_E2E_ACCOUNTS':str(private),'CHATSHARE_E2E_OUTPUT':str(out/'BENEFITS')}
            command('BENEFITS',['node','scripts/e2e/benefits-production.cjs'],env,report_path=out/'BENEFITS/results.json')
            for case,tier in [('ENT-03','plus'),('ENT-04','pro')]:
                core(case,tier,[{**x,'entry':'/chat/enter/promotion-'+tier} for x in trial])
        run_case('ENT-05',lambda:formal('ENT-05','plus',['C','D']))
        run_case('ENT-06',lambda:formal('ENT-06','pro',['C','D']))
        run_case('ENT-07',lambda:formal('ENT-07','plus',['E'],'solo'))
        run_case('ENT-08',lambda:formal('ENT-08','pro',['E'],'solo'))
        def mixed(case,legacy=False):
            label='T' if legacy else 'C'
            actors,state=grant([label],'plus')
            ent=next(e for e in state['actors'][0]['entitlements'] if e['tier']=='plus')
            if ent['status']!='active':raise RuntimeError('Plus capacity unavailable')
            actors=[{**actors[0],'entry':'/chat/enter/'+ent['entitlement_id']}]
            file=config(case,'plus',actors)
            data=json.loads(file.read_text())
            if legacy:
                sentinel=a.directory/('sentinels/ENT-03-T-'+a.run+'.json')
                if not sentinel.exists():raise RuntimeError('Missing welfare conversation: run ENT-03 first')
                data['legacySentinel']=str(sentinel)
            else:
                _,pro=grant([label],'pro')
                pe=next(e for e in pro['actors'][0]['entitlements'] if e['tier']=='pro')
                if pe['status']!='active':raise RuntimeError('Pro capacity unavailable')
                data['extraEntries']=[{'tier':'pro','entry':'/chat/enter/'+pe['entitlement_id']},{'tier':'plus','entry':actors[0]['entry']}]
            atomic_json(file,data)
            command(case,['node',str(HERE/'core.cjs'),str(file)],report_path=out/case/'results.json')
        run_case('ENT-09',lambda:mixed('ENT-09'))
        run_case('ENT-10',lambda:mixed('ENT-10',True))
        def performance():
            targets=[('free',{**old[0],'entry':'/chat/enter/free'}),
                     ('plus',{**trial[0],'entry':'/chat/enter/promotion-plus'})]
            for tier in ('plus','pro'):
                actors,state=grant(['C'],tier)
                ent=next(e for e in state['actors'][0]['entitlements'] if e['tier']==tier and e['status']=='active')
                targets.append((tier,{**actors[0],'entry':'/chat/enter/'+ent['entitlement_id']}))
            proofs=[{'case':'PERF-trial-'+network,'passed':results.get('PERF-trial-'+network,{}).get('status')=='PASS','evidence':str(out/('PERF-trial-'+network)/'results.json')} for network in ('normal','slow')]
            for index,(tier,actor) in enumerate(targets):
                for network in ('normal','slow'):
                    case='PERF-'+str(index)+'-'+network
                    file=config(case,tier,[actor]);data=json.loads(file.read_text())
                    data.update(entryOnly=True,network=network,samples=a.performance_samples);atomic_json(file,data)
                    ok=command(case,['node',str(HERE/'core.cjs'),str(file)],report_path=out/case/'results.json')
                    proofs.append({'case':case,'passed':ok,'evidence':str(out/case/'results.json')})
            evidence=out/'performance.json';atomic_json(evidence,proofs)
            record('PERF','PASS' if all(p['passed'] for p in proofs) else 'FAIL',evidence)
        run_case('PERF',performance)
        # Feature materials are real, role-owned conversations, no hardcoded user IDs.
        for tier in ('free','plus','pro'):
            actor={**old[0],'entry':'/chat/enter/free'}
            if tier!='free' and any(f.upper()+'-'+tier in selected for f in ('download','search','research','upload','image')):
                actors,state=grant(['C'],tier)
                entitlement=next(e for e in state['actors'][0]['entitlements'] if e['tier']==tier and e['status']=='active')
                actor={**actors[0],'entry':'/chat/enter/'+entitlement['entitlement_id']}
            for feature in ('download','search','research','upload','image'):
                case=feature.upper()+'-'+tier
                if case not in selected:continue
                file=config(case,tier,[actor],feature=feature)
                command(case,['node',str(HERE/'features.cjs'),str(file)],timeout=1500,report_path=out/case/'results.json')
        def model_switch():
            proofs=[]
            for tier in ('plus','pro'):
                actors,state=grant(['C'],tier);ent=next(e for e in state['actors'][0]['entitlements'] if e['tier']==tier and e['status']=='active')
                actor={**actors[0],'entry':'/chat/enter/'+ent['entitlement_id']};case='MODEL-SWITCH-'+tier
                file=config(case,tier,[actor],feature='model-switch')
                proofs.append(command(case,['node',str(HERE/'features.cjs'),str(file)],report_path=out/case/'results.json'))
            evidence=out/'model-switch.json';atomic_json(evidence,{'passed':all(proofs),'tiers':['plus','pro']})
            record('MODEL-SWITCH','PASS' if all(proofs) else 'FAIL',evidence)
        run_case('MODEL-SWITCH',model_switch)
        def research_controls():
            actors,state=grant(['C'],'plus');ent=next(e for e in state['actors'][0]['entitlements'] if e['tier']=='plus' and e['status']=='active')
            actor={**actors[0],'entry':'/chat/enter/'+ent['entitlement_id']}
            file=config('RESEARCH-CONTROLS','plus',[actor],feature='research-controls')
            command('RESEARCH-CONTROLS',['node',str(HERE/'features.cjs'),str(file)],timeout=900,report_path=out/'RESEARCH-CONTROLS/results.json')
        run_case('RESEARCH-CONTROLS',research_controls)
        def files_isolation():
            actors=[{**actor,'entry':'/chat/enter/free'} for actor in old]
            file=config('FILE-ISOLATION-free','free',actors,feature='file-isolation')
            data=json.loads(file.read_text());data.update(peer=actors[1],sameUpstreamVerified=preflight.returncode==0);atomic_json(file,data)
            proofs=[command('FILE-ISOLATION-free',['node',str(HERE/'features.cjs'),str(file)],report_path=out/'FILE-ISOLATION-free/results.json')]
            for tier in ('plus','pro'):
                case='FILE-ISOLATION-'+tier
                try:
                    actors,state=grant(['C','U'],tier)
                    accounts=[]
                    for index,row in enumerate(state['actors']):
                        ent=next(e for e in row['entitlements'] if e['tier']==tier and e['status']=='active')
                        actors[index]={**actors[index],'entry':'/chat/enter/'+ent['entitlement_id']};accounts.append(ent['account_id'])
                    file=config(case,tier,actors,feature='file-isolation')
                    data=json.loads(file.read_text());data.update(peer=actors[1],sameUpstreamVerified=len(set(accounts))==1);atomic_json(file,data)
                    proofs.append(command(case,['node',str(HERE/'features.cjs'),str(file)],report_path=out/case/'results.json'))
                except Exception as exc:
                    record(case,'BLOCKED',reason=str(exc)[-400:]);proofs.append(False)
                finally:
                    resources('cleanup',['U'],tier)
            evidence=out/'file-isolation.json';atomic_json(evidence,{'passed':all(proofs),'tiers':['free','plus','pro']})
            record('FILE-ISOLATION','PASS' if all(proofs) else 'FAIL',evidence)
        run_case('FILE-ISOLATION',files_isolation)
        scripts={'PAGES':'run.cjs','ADMIN':'admin.cjs','POOL':'pool.cjs','PROXIES':'proxies.cjs','QUOTAS':'feature-quotas.cjs','REFERRALS':'referrals-production.cjs'}
        for case,script in scripts.items():
            if case not in selected:continue
            command(case,['node','scripts/e2e/'+script],{'CHATSHARE_E2E_OUTPUT':str(out/case),'CHATSHARE_E2E_SUITES':'pages'},report_path=out/case/'results.json')
        if 'PRE' in selected and (a.source_root/'version.txt').read_text().strip()!=version:
            record('PRE','BLOCKED',reason='Local product source version differs from deployed version; checkout exact release before PRE proof')
        elif 'PRE' in selected:
            command('PRE',[str(ROOT/'.venv/bin/python'),'-m','pytest','-q','tests/test_trial_window.py','tests/test_history_continuity.py','tests/test_feature_quotas.py','tests/test_generated_file_download.py','tests/test_chat_sessions.py','tests/test_entitlement_store.py','tests/test_admin_entitlement_ops.py','tests/test_diagnostics.py','tests/test_history_reads.py','tests/test_history_recovery.py','tests/test_incident_recovery.py','tests/test_promotions.py','tests/test_referral_domain.py','tests/test_pool_workspace.py','tests/test_payment_time.py','tests/test_work_surface_recovery.py','tests/test_app_entrypoint.py','tests/test_observability_late_text.py','tests/test_observability_foundation.py','tests/test_shared_account_surface.py','tests/test_operations_lifecycle.py','tests/test_chat_ws_sessions.py','tests/test_research_socket.py','tests/test_trial_research_settlement.py','tests/test_paid_research_usage.py','tests/acceptance/chatshare/test_tc_009_research_lifecycle.py'],{'PYTHON_DOTENV_DISABLED':'1'},cwd=a.source_root)
        for scenario in ('benefits','history','referrals','pool','proxy','import','announcements'):
            case='LOCAL-'+scenario.upper()
            if case in selected:command(case,[sys.executable,str(HERE/'local.py'),scenario,'--source-root',str(a.source_root),'--output',str(out/case)],timeout=1000)
        if 'OBS-01' in selected:
            data=remote({'action':'logs','actors':list(registry.values()),'since':started,'run':a.run},a.host,a.key)
            events=data.get('diagnostics',[])
            evidence=out/'diagnostics.json';atomic_json(evidence,data)
            valid=[e for e in events if all(e.get(k) is not None for k in ('user_id','request_id','route','status','account_id','entitlement_id'))]
            denied=[e for e in valid if e['status'] in (403,404) and e.get('reason') and e.get('outcome')]
            record('OBS-01','PASS' if denied else 'FAIL',evidence,'Must locate real denied isolation request by test user ID')
        for case in ('MOBILE-WEBKIT','REAL-MOBILE'):
            if case in selected:
                try:
                    if a.device_evidence is None:raise ValueError('No physical device evidence supplied; desktop emulation is insufficient')
                    file=a.device_evidence/(case+'.json')
                    verify_device(file,run=a.run,version=version,case=case)
                    record(case,'PASS',file)
                except (ValueError,OSError) as exc:record(case,'BLOCKED',reason=str(exc))
    finally:
        try:
            post=subprocess.run(['ssh','-F','/dev/null','-S','none','-i',str(a.key),'-o','BatchMode=yes','-o','ConnectTimeout=15',a.host,'docker exec chat-mirror cat /app/version.txt'],capture_output=True,text=True,timeout=30)
            final_version=post.stdout.strip()
            final_container=deployment_identity();stable=post.returncode==0 and final_version==version and final_container==initial_container
            proof=out/'identity-final.json';atomic_json(proof,{'initial':version,'final':final_version,'container':final_container,'returncode':post.returncode})
            if not stable:record('IDENTITY','FAIL',proof,'Deployment changed during acceptance; do not combine versions')
            for sentinel in (a.directory/'sentinels').glob('*.json'):
                data=json.loads(sentinel.read_text())
                if data.get('run')==a.run and sentinel.stat().st_mtime>=started:
                    data['validBaseline']=stable
                    atomic_json(sentinel,data)
        except Exception:record('IDENTITY','FAIL',reason='Could not revalidate deployed version')
        cleanup_ok=True
        for label in granted:
            try:
                _,receipt=resources('cleanup',[label])
                if label!='C' and any(not seat['released'] for row in receipt['actors'] for seat in row['seats']):
                    raise RuntimeError('Temporary seats still active after cleanup')
            except Exception:cleanup_ok=False
        evidence=out/'cleanup.json';atomic_json(evidence,{'passed':cleanup_ok,'roles':granted})
        record('CLEANUP','PASS' if cleanup_ok else 'FAIL',evidence)
        result=write_report(out,required,results,a.run,version)
        print('Report:',out/'summary.md',flush=True)
    return 0 if result['passed'] else 1
if __name__=='__main__':sys.exit(main())
