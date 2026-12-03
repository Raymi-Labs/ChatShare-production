"""Host management regressions: real SQLite, synthetic Docker/GitHub only."""
import io
import json
import sqlite3
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

import pytest

DEPLOY=Path(__file__).parents[1]/'deploy'
sys.path.insert(0,str(DEPLOY/'manager'))
import chatshare_update as ops
import github_release as gh
import install_cli

OLD='a'*40
NEW='b'*40
IMAGE='sha256:'+'c'*64


def ci():
    run=dict(head_sha=NEW,status='completed',conclusion='success',path=gh.WORKFLOW,repository={'full_name':gh.REPO},head_repository={'full_name':gh.REPO},event='push',id=42,run_attempt=1)
    jobs=[]
    for name in ['test-carpool','test-mirror-mvp','dependency-audit']:
        steps=['Audit locked runtime packages'] if name=='dependency-audit' else ['Full component suite','Retain JUnit evidence in logs']
        jobs.append(dict(name=name,conclusion='success',steps=[dict(name=s,conclusion='success') for s in steps]))
    return run,dict(total_count=len(jobs),jobs=jobs)


@pytest.mark.parametrize('field,value',[('head_sha',OLD),('conclusion','failure'),('status','in_progress'),('path','other.yml'),('event','pull_request'),('repository',{'full_name':'other/repo'}),('head_repository',{'full_name':'fork/repo'})])
def test_ci_rejects_wrong_identity(field,value):
    run,jobs=ci();run[field]=value
    with pytest.raises(gh.ReleaseError):gh.validate_ci(run,jobs,NEW)


@pytest.mark.parametrize('failure',['missing-job','missing-step','skipped-step','paginated'])
def test_ci_rejects_partial_or_skipped_suites(failure):
    run,jobs=ci()
    if failure=='missing-job':jobs['jobs'].pop();jobs['total_count']-=1
    if failure=='missing-step':jobs['jobs'][0]['steps'].pop()
    if failure=='skipped-step':jobs['jobs'][1]['steps'][0]['conclusion']='skipped'
    if failure=='paginated':jobs['total_count']+=1
    with pytest.raises(gh.ReleaseError):gh.validate_ci(run,jobs,NEW)


def test_ci_receipt_has_authoritative_source():
    evidence=gh.validate_ci(*ci(),NEW)
    assert evidence['verification']=='github-live-https' and evidence['run_id']==42 and evidence['sha']==NEW


def test_latest_excludes_commercial_prerelease_and_ops(monkeypatch):
    api=gh.GitHub()
    monkeypatch.setattr(api,'api',lambda p:[{'ref':'refs/tags/'+s} for s in ['v4.0.0','v3.4.41','v3.4.42-ops.1','v3.4.9','v3.4.42-rc.1']])
    assert api.latest()=='v3.4.41'
    with pytest.raises(gh.ReleaseError):api.resolve('v4.0.0')


@pytest.mark.parametrize('status,base',[('behind',NEW),('diverged',OLD),('ahead',NEW)])
def test_compare_rejects_backward_or_divergent_target(monkeypatch,status,base):
    api=gh.GitHub()
    monkeypatch.setattr(api,'api',lambda p:dict(status=status,merge_base_commit={'sha':base},files=[]))
    with pytest.raises(gh.ReleaseError):api.changes(OLD,NEW)


def test_token_permissions_and_redirect_do_not_expose_secret(tmp_path):
    token=tmp_path/'token';token.write_text('synthetic-not-a-real-token');token.chmod(0o644)
    with pytest.raises(gh.ReleaseError):gh.GitHub(token).token()
    token.chmod(0o600);assert gh.GitHub(token).token()=='synthetic-not-a-real-token'
    link=tmp_path/'link';link.symlink_to(token)
    with pytest.raises(gh.ReleaseError):gh.GitHub(link).token()
    req=urllib.request.Request('https://api.github.com/example',headers={'Authorization':'Bearer synthetic'})
    redirect=gh.SafeRedirect()
    safe=redirect.redirect_request(req,None,302,'',{},'https://codeload.github.com/example')
    assert safe.get_header('Authorization') is None
    with pytest.raises(gh.ReleaseError):redirect.redirect_request(req,None,302,'',{},'https://evil.example/')


def archive(path,name='prefix/carpool/file.txt',kind=tarfile.REGTYPE):
    with tarfile.open(path,'w:gz') as tf:
        entry=tarfile.TarInfo(name);entry.type=kind
        if kind==tarfile.REGTYPE:entry.size=4;tf.addfile(entry,io.BytesIO(b'test'))
        else:entry.linkname='/etc/passwd';tf.addfile(entry)


@pytest.mark.parametrize('name,kind',[('../escape',tarfile.REGTYPE),('/absolute',tarfile.REGTYPE),('prefix/link',tarfile.SYMTYPE),('prefix/hard',tarfile.LNKTYPE)])
def test_archive_traversal_and_links_rejected(tmp_path,name,kind):
    path=tmp_path/'src.tgz';archive(path,name,kind)
    with pytest.raises(gh.ReleaseError):gh.extract_source(path,tmp_path/'out')
    assert not (tmp_path/'out').exists()


def test_source_cache_detects_local_changes(tmp_path):
    class Source:
        def download(self,sha,target):archive(target)
    manager=ops.Manager(tmp_path,github=Source())
    source=manager.source(NEW)
    assert manager.source(NEW)==source
    (source/'carpool/file.txt').write_text('changed')
    with pytest.raises(gh.ReleaseError,match='缓存'):manager.source(NEW)


class Docker:
    def __init__(self):
        self.calls=[]
        self.config={'name':'test-manager','services':{'site':{'image':'chatshare-public-site:'+OLD},'mirror':{'image':'chatshare-public-mirror:stale'},'worker':{'image':'worker:keep'}}}
        self.containers={s:{'Id':'id-'+s,'Name':'/test-manager-'+s+'-1','Image':IMAGE,'State':{'Status':'running','Running':True},'Config':{'Image':'chatshare-public-'+s+':'+OLD,'Labels':{'org.opencontainers.image.revision':OLD,'com.docker.compose.project':'test-manager','com.docker.compose.service':s}}} for s in ['site','mirror','worker']}
    def __call__(self,args,cwd=None,**kw):
        args=list(map(str,args));self.calls.append(args)
        if 'config' in args:return subprocess.CompletedProcess(args,0,json.dumps(self.config),'')
        if 'ps' in args:return subprocess.CompletedProcess(args,0,'id-'+args[-1],'')
        if args[:2]==['docker','inspect']:return subprocess.CompletedProcess(args,0,json.dumps([self.containers[args[-1].removeprefix('id-')]]),'')
        return subprocess.CompletedProcess(args,0,'','')


@pytest.fixture
def instance(tmp_path):
    (tmp_path/'site-state').mkdir()
    (tmp_path/'site-state/public-environment.json').write_text(json.dumps({'purpose':'public-benefit'}))
    for name in ['.env','compose.yml']:(tmp_path/name).write_text('synthetic-private-configuration')
    with sqlite3.connect(tmp_path/'site-state/public.sqlite3') as db:
        db.executescript('CREATE TABLE pb_tasks(state TEXT); CREATE TABLE schema_migrations(version INTEGER); INSERT INTO schema_migrations VALUES(35); CREATE TABLE sentinel(value TEXT); INSERT INTO sentinel VALUES("retained");')
    docker=Docker();manager=ops.Manager(tmp_path,runner=docker);manager.require()
    return manager,docker


def test_start_preserves_existing_image_despite_configuration_drift(instance):
    manager,docker=instance
    assert manager.state()['services']['mirror']['configuration_differs']
    manager.lifecycle('start',['site','mirror'],0)
    assert ['docker','start','id-mirror'] in docker.calls
    assert not any('up' in c or 'down' in c for c in docker.calls)
    assert not any('id-worker' in c for c in docker.calls if c[:2] in (['docker','start'],['docker','stop']))


def test_stop_drain_timeout_preserves_running_tasks_and_services(instance):
    manager,docker=instance
    with sqlite3.connect(manager.database) as db:db.execute("INSERT INTO pb_tasks VALUES('running')")
    with pytest.raises(gh.ReleaseError,match='超时'):manager.lifecycle('stop',['site','mirror'],0)
    assert not any('stop' in c for c in docker.calls)
    assert ops.drain.change(manager.database,'check','status')['gate'] is None
    with sqlite3.connect(manager.database) as db:assert db.execute('SELECT state FROM pb_tasks').fetchone()[0]=='running'


def test_stop_start_gate_and_database_survive(instance):
    manager,docker=instance
    manager.lifecycle('stop',['site','mirror'],0)
    assert ops.drain.change(manager.database,'check','status')['gate']['phase']=='sealed'
    manager.lifecycle('start',['site','mirror'],0)
    assert ops.drain.change(manager.database,'check','status')['gate'] is None
    with sqlite3.connect(manager.database) as db:assert db.execute('SELECT value FROM sentinel').fetchone()[0]=='retained'


def test_backup_is_consistent_private_and_preserves_config(instance):
    manager,_=instance;path=Path(manager.backup())
    assert (path/'.env').read_text()=='synthetic-private-configuration'
    assert (path/'.env').stat().st_mode&0o777==0o600
    with sqlite3.connect(path/'public.sqlite3') as db:
        assert db.execute('PRAGMA quick_check').fetchone()[0]=='ok'
        assert db.execute('SELECT value FROM sentinel').fetchone()[0]=='retained'


def test_plan_selects_only_changed_component(instance):
    manager,_=instance
    class API:
        def latest(self):return 'v3.4.42'
        def resolve(self,tag):return NEW
        def evidence(self,sha):return gh.validate_ci(*ci(),sha)
        def changes(self,a,b):return ['carpool/carpool/public_web.py','carpool/deploy/manager/chatshare_update.py']
    manager.github=API();plan=manager.plan()
    assert plan['services']==['site'] and plan['expected_images']=={'site':IMAGE}


def test_release_lock_excludes_lifecycle(instance):
    manager,docker=instance
    with ops.lock(manager.root/'.release.lock'):
        with pytest.raises(gh.ReleaseError,match='正在执行'):manager.lifecycle('stop',['site'],0)
    assert not any('stop' in c for c in docker.calls)


def test_install_refuses_existing_directory(instance):
    manager,_=instance
    args=ops.parser().parse_args(['install','--site-origin','https://public.example','--mirror-origin','https://mirror.example','--runner-host','runner.example','--yes'])
    with pytest.raises(gh.ReleaseError,match='已存在'):ops.install_service(manager,args)


def test_install_refuses_project_collision_before_build(tmp_path):
    calls=[]
    def run(args,**kw):calls.append(args);return subprocess.CompletedProcess(args,0,'existing-container','')
    manager=ops.Manager(tmp_path/'fresh',runner=run)
    args=ops.parser().parse_args(['install','--site-origin','https://public.example','--mirror-origin','https://mirror.example','--runner-host','runner.example','--yes'])
    with pytest.raises(gh.ReleaseError,match='已有容器'):ops.install_service(manager,args)
    assert not manager.root.exists() and len(calls)==1


def test_cli_installer_is_immutable_and_does_not_touch_services(tmp_path):
    prefix=tmp_path/'opt';bin_dir=tmp_path/'bin';result=install_cli.install(prefix,bin_dir,'test.1')
    assert result['application_services']=='unchanged'
    assert (prefix/'current').resolve()==prefix/'test.1'
    assert (bin_dir/'chatshare-update').stat().st_mode&0o777==0o755
    install_cli.install(prefix,bin_dir,'test.1')
    (prefix/'test.1/manager/chatshare_update.py').write_text('tampered')
    with pytest.raises(ValueError,match='conflict'):install_cli.install(prefix,bin_dir,'test.1')


def test_cli_installer_does_not_change_current_when_command_unowned(tmp_path):
    prefix=tmp_path/'opt';bin_dir=tmp_path/'bin';bin_dir.mkdir()
    (bin_dir/'chatshare-update').write_text('existing user command')
    with pytest.raises(ValueError,match='not_owned'):install_cli.install(prefix,bin_dir,'test.1')
    assert not (prefix/'current').exists()


def rollback_record(manager):
    release=manager.root/'releases/v3.4.42';release.mkdir(parents=True)
    (release/'prior-services.json').write_text(json.dumps({'site':{'image':IMAGE,'revision':OLD}}))
    (release/'evidence.json').write_text(json.dumps({'sha':NEW}))
    (release/'.env').write_text('PUBLIC_REVISION='+OLD+'\n')
    (manager.root/'.env').write_text('PUBLIC_REVISION='+NEW+'\n')
    return release


def test_rollback_accepts_interrupted_recreation_with_new_env_and_old_container(instance):
    manager,docker=instance;rollback_record(manager)
    def runner(args,**kw):
        if args[:3]==['docker','image','inspect']:
            return subprocess.CompletedProcess(args,0,json.dumps([{'Config':{'Labels':{'org.opencontainers.image.revision':OLD,'chatshare.schema_min':'19','chatshare.schema_max':'35'}}}]),'')
        return docker(args,**kw)
    manager.runner=runner
    assert manager.rollback_plan('v3.4.42',['site'])['expected']['site']==NEW


def test_rollback_refuses_unrelated_newer_deployment(instance):
    manager,docker=instance;rollback_record(manager)
    docker.containers['site']['Config']['Labels']['org.opencontainers.image.revision']='e'*40
    with pytest.raises(gh.ReleaseError,match='另一版本'):manager.rollback_plan('v3.4.42',['site'])


def test_promotion_fences_a_changed_running_image_before_backup(instance,monkeypatch):
    manager,docker=instance
    (manager.root/'releases').mkdir()
    def command(args,root):
        if args[:3]==['docker','image','inspect']:
            return json.dumps([{'Id':'sha256:'+'d'*64,'Config':{'Labels':{'org.opencontainers.image.revision':NEW,'chatshare.schema_min':'19','chatshare.schema_max':'35'}}}])
        return json.dumps([docker.containers['site']])
    monkeypatch.setattr(ops.promote_guarded,'run',command)
    before=(manager.root/'.env').read_text()
    with pytest.raises(ValueError,match='production_changed'):
        ops.promote_guarded.promote(manager.root,'v3.4.42',NEW,['site'],project=manager.project,compose_files=manager.files,expected_images={'site':'different'},evidence_provider=lambda s:gh.validate_ci(*ci(),s))
    assert (manager.root/'.env').read_text()==before
    assert not (manager.root/'releases/v3.4.42').exists()


def test_retained_old_containers_are_never_selected_or_started(instance):
    manager,docker=instance
    old=json.loads(json.dumps(docker.containers['mirror']))
    old.update(Id='id-backup',Name='/test-manager-mirror-1-before-v3-4-40')
    old['State']={'Status':'exited','Running':False}
    def runner(args,**kw):
        if 'ps' in args and args[-1]=='mirror':
            return subprocess.CompletedProcess(args,0,'id-backup\nid-mirror\n','')
        if args[:2]==['docker','inspect'] and 'id-backup' in args:
            return subprocess.CompletedProcess(args,0,json.dumps([old,docker.containers['mirror']]),'')
        return docker(args,**kw)
    manager.runner=runner
    assert manager.state()['services']['mirror']['state']=='running'
    manager.lifecycle('start',['mirror'],0)
    assert ['docker','start','id-mirror'] in docker.calls
    assert not any(c[:2]==['docker','start'] and 'id-backup' in c for c in docker.calls)
