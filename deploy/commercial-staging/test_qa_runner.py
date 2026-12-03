import importlib.util
import subprocess
from pathlib import Path
from uuid import uuid4

spec=importlib.util.spec_from_file_location('qa_runner',Path(__file__).with_name('qa_runner.py'))
qa=importlib.util.module_from_spec(spec)
spec.loader.exec_module(qa)


def test_preflight_then_private_handoff_or_release(monkeypatch):
    cfg=dict(control_container='c',acceptance_container='a',control_db='/state/control.db',operators=['admin:tester'])
    run=str(uuid4())
    ticket=b't'*43+b'\n'
    calls=[]
    def docker(container,args,*,pipe=None):
        calls.append((container,args,pipe))
        if args[-1]=='--check':
            return b'acceptance_subject_ready\n'
        if args[-1]=='--ticket-stdout':
            assert ticket not in args
            return ticket
        if container=='a':
            assert pipe==ticket
            raise subprocess.TimeoutExpired('fixture',8)
        assert args[-2:]==['close',run]
        return b'released\n'
    monkeypatch.setattr(qa,'docker',docker)
    data=dict(op='open',actor='admin:tester',run_id=run,account_id='acct')
    assert qa.command(cfg,{**data,'actor':'admin:other'})=={'error':'forbidden'}
    assert qa.command(cfg,{**data,'control_db':'/tmp/evil'})=={'error':'invalid_qa_request'}
    assert not calls
    assert qa.command(cfg,data)=={'error':'qa_offer_failed_returned'}
    assert [c[0] for c in calls]==['a','c','a','c']
