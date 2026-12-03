"""Leader-owned regression: an unsuccessful flush must not consume events."""
import pytest

from mirror_control.logging import Event, Writer


def test_failed_flush_can_be_retried_without_event_loss(db, monkeypatch):
    writer = Writer(db)
    original_write = db.write_now
    fail = True

    def fail_once(operation):
        nonlocal fail
        if fail:
            fail = False
            raise RuntimeError("synthetic transient storage failure")
        return original_write(operation)

    monkeypatch.setattr(db, "write_now", fail_once)
    writer.submit(Event("site", "ingress", "http.request", request_id="log01-probe"))
    with pytest.raises(RuntimeError, match="synthetic transient"):
        writer.flush()
    writer.flush()
    count = db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM log_events WHERE request_id='log01-probe'"
    ).fetchone()[0])
    assert count == 1, "The failed batch must remain available for retry"
