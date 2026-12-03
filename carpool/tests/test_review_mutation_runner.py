import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

spec=importlib.util.spec_from_file_location('mutation_check',Path(__file__).parents[2]/'tools/mutation_check.py')
runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)


def test_mutation_preflight_refuses_noop():
    with pytest.raises(ValueError):runner.changed('original','s=s.replace("missing","changed")')


@pytest.mark.parametrize('exitcode',[0,1,2,5])
def test_real_test_exit_code_is_preserved(tmp_path,exitcode):
    assert runner.run_tests(tmp_path,tmp_path/'result.log',[sys.executable,'-c',f'raise SystemExit({exitcode})'])==exitcode


@pytest.mark.parametrize('snapshot',[False,True])
@pytest.mark.parametrize('code,expected',[("s=s.replace('1','2')",0),("s=s.replace('# old','# new')",1)])
def test_mutation_uses_isolated_worktree_and_detects_survivors(tmp_path,code,expected,snapshot):
    root=tmp_path/'repo';root.mkdir()
    project=root/'app';project.mkdir()
    (project/'value.py').write_text('VALUE = 1\n# old\n')
    (project/'test_value.py').write_text('from value import VALUE\ndef test_value(): assert VALUE == 1\n')
    script=project/'mutate.sh'
    script.write_text(": <<'MUTATIONS'\nM1|value.py|"+code+'\nMUTATIONS\n')
    for cmd in (['git','init'],['git','add','.'],['git','-c','user.name=Test','-c','user.email=test@example.test','commit','-m','fixture']):
        subprocess.run(cmd,cwd=root,check=True,capture_output=True)
    assert runner.check(script,snapshot=snapshot)==expected
    assert (project/'value.py').read_text()=='VALUE = 1\n# old\n'


def test_interrupt_reaps_the_test_process(tmp_path):
    import os
    import signal
    import time
    child_id=tmp_path/'child.pid'
    invocation=(f"import importlib.util; from pathlib import Path; "
                f"s=importlib.util.spec_from_file_location('r',{str(Path(runner.__file__))!r}); "
                "r=importlib.util.module_from_spec(s); s.loader.exec_module(r); "
                f"r.run_tests(Path({str(tmp_path)!r}),Path({str(tmp_path/'run.log')!r}),"
                f"[{sys.executable!r},'-c',"
                f"{('import os,time; from pathlib import Path; Path('+repr(str(child_id))+').write_text(str(os.getpid())); time.sleep(30)')!r}])")
    parent=subprocess.Popen([sys.executable,'-c',invocation],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        for _ in range(100):
            if child_id.exists():break
            time.sleep(.02)
        assert child_id.exists()
        pid=int(child_id.read_text())
        parent.send_signal(signal.SIGINT)
        parent.communicate(timeout=7)
        assert parent.returncode!=0
        with pytest.raises(ProcessLookupError):os.kill(pid,0)
    finally:
        if parent.poll() is None:
            parent.terminate();parent.wait(timeout=5)


def test_fixture_infrastructure_error_is_not_a_killed_mutant(tmp_path):
    (tmp_path/'test_broken.py').write_text('import pytest\n@pytest.fixture\ndef broken(): raise OSError("infrastructure unavailable")\ndef test_probe(broken): assert True\n')
    assert runner.run_tests(tmp_path,tmp_path/'infra.log')==2


@pytest.mark.parametrize('phase',['setup','call','teardown'])
@pytest.mark.parametrize('error',['OSError("infrastructure unavailable")','TimeoutError("deadline")','__import__("subprocess").TimeoutExpired("probe",1)'])
def test_infrastructure_classification_in_all_phases(tmp_path,phase,error):
    if phase=='call': body='def test_probe(): raise '+error+'\n'
    elif phase=='setup': body='import pytest\n@pytest.fixture\ndef probe(): raise '+error+'\ndef test_probe(probe): assert True\n'
    else: body='import pytest\n@pytest.fixture\ndef probe():\n    yield\n    raise '+error+'\ndef test_probe(probe): assert True\n'
    (tmp_path/'test_probe.py').write_text(body)
    assert runner.run_tests(tmp_path,tmp_path/'result.log')==2


def test_product_type_error_still_kills_mutant(tmp_path):
    (tmp_path/'test_probe.py').write_text('def test_probe(): raise TypeError("product regression")\n')
    assert runner.run_tests(tmp_path,tmp_path/'result.log')==1


def test_mutant_infrastructure_never_increases_killed(tmp_path,capsys):
    project=tmp_path/'repo'/'app';project.mkdir(parents=True)
    (project/'value.py').write_text('VALUE = 1\n')
    (project/'test_value.py').write_text('from value import VALUE\ndef test_value():\n    if VALUE == 2: raise OSError("infrastructure unavailable")\n    assert VALUE == 1\n')
    script=project/'mutate.sh';script.write_text(": <<'MUTATIONS'\nM1|value.py|s=s.replace('1','2')\nMUTATIONS\n")
    for cmd in (['git','init'],['git','add','.'],['git','-c','user.name=Test','-c','user.email=test@example.test','commit','-m','fixture']):
        subprocess.run(cmd,cwd=project.parent,check=True,capture_output=True)
    assert runner.check(script,snapshot=True)==2
    assert 'killed=0 infra=1' in capsys.readouterr().out


@pytest.mark.parametrize('project',['carpool','mirror-mvp'])
def test_mutate_wrapper_preserves_arguments(project):
    import os
    root=Path(__file__).parents[2]
    result=subprocess.run(['bash',str(root/project/'mutate.sh'),'--preflight','--labels','Q2D','--snapshot'],
        env={**os.environ,'MUTATION_PYTHON':'/bin/echo'},capture_output=True,text=True,check=True)
    assert result.stdout.strip().endswith('--preflight --labels Q2D --snapshot')
