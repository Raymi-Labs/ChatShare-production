"""Unknown task recovery is explicit audited cancellation, never success."""
import importlib.util
from pathlib import Path

import pytest

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account

spec = importlib.util.spec_from_file_location('abandon_tool', Path(__file__).resolve().parents[1] /
    'deploy/public-slots/abandon_unknown_tasks.py')
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def test_unknown_abandon_preserves_known_current_tasks_history_and_audit(db, at, monkeypatch):
    monkeypatch.setattr(clock, "now", lambda: at)
    add_account(db)
    visitor = db.write_now(lambda c: pb.create_visitor_on(c, at))
    lease = db.write_now(lambda c: pb.acquire_on(c, visitor, 'plus', at))
    def setup(c):
        for task,started in [('unknown',at),('conversation',at),('file',at),('new',at+20),('done',at)]:
            pb.start_task_on(c, lease.lease_id, task, 'chat', started)
        c.execute("UPDATE pb_tasks SET conversation_id='owned' WHERE task_id='conversation'")
        c.execute("INSERT INTO pb_task_files VALUES ('file','file-owned')")
        pb.finish_task_on(c, lease.lease_id, 'done', 'completed', at+1)
        c.execute('INSERT INTO pb_content VALUES (?,?,?,?)', (lease.account_id,'owned',lease.owner_id,at))
    db.write_now(setup)
    def preview(c):
        before = c.total_changes
        result = tool.candidates(c,at+10)
        assert c.total_changes == before
        return result
    assert len(db.read_now(preview)) == 1
    with pytest.raises(RuntimeError, match='Eligible set changed'):
        db.write_now(lambda c: tool.abandon_on(c,at+10,2,at+30))
    assert db.write_now(lambda c: tool.abandon_on(c,at+10,1,at+30)) == 1
    states = db.read_now(lambda c: dict(c.execute('SELECT task_id,state FROM pb_tasks')))
    assert states == dict(unknown='cancelled',conversation='running',file='running',new='running',done='completed')
    assert db.read_now(lambda c: c.execute('SELECT count(*) FROM pb_content').fetchone()[0]) == 1
    event = db.read_now(lambda c: c.execute("SELECT * FROM audit_events WHERE action='public.task.abandon'").fetchone())
    assert event['target'] == 'unknown' and 'UNKNOWN' in event['detail']
    assert db.write_now(lambda c: tool.abandon_on(c,at+10,0,at+31)) == 0
