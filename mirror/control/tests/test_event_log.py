"""事件日志与重放（Phase 2 · 任务 2.8，不变量 I8）。"""
import sqlite3

import pytest

from mirror_control import event_log


@pytest.fixture()
def conn():
    connection = sqlite3.connect(":memory:")
    event_log.install(connection)
    yield connection
    connection.close()


def add(conn, request_id, kind, account="acct", seat="c-1", action="reserve", at=1.0):
    return event_log.append(conn, request_id=request_id, kind=kind, account_id=account,
                            seat=seat, payload={"action": action}, at=at)


def test_append_returns_a_monotonic_sequence(conn):
    first = add(conn, "r1", "reserve")
    second = add(conn, "r2", "reserve")
    assert second > first


def test_replay_reconstructs_occupancy(conn):
    """重放必须从事件还原出当前占用。

    如果重放结果和账本不一致，I8 就不成立——故障时无法判断"应该是多少"。
    """
    add(conn, "r1", "reserve")
    add(conn, "r2", "reserve")
    add(conn, "r3", "release", action="release")
    state = event_log.replay(event_log.events(conn))
    assert state["c-1"]["occupied"] == 1


def test_duplicate_request_id_is_ignored(conn):
    """同一 (request_id, kind) 重发只生效一次（I7）。

    超时重发是常态；重复扣减会让容量凭空消失，最后表现为"没人用却说满了"。
    """
    first = add(conn, "r1", "reserve")
    again = add(conn, "r1", "reserve")
    assert again == first
    assert event_log.replay(event_log.events(conn))["c-1"]["occupied"] == 1


def test_same_request_id_different_kind_is_a_new_event(conn):
    first = add(conn, "r1", "reserve")
    second = add(conn, "r1", "release", action="release")
    assert second != first


def test_since_is_exclusive(conn):
    first = add(conn, "r1", "reserve")
    add(conn, "r2", "reserve")
    later = list(event_log.events(conn, since=first))
    assert [event.request_id for event in later] == ["r2"]


def test_release_never_goes_negative(conn):
    add(conn, "r1", "release", action="release")
    assert event_log.replay(event_log.events(conn))["c-1"]["occupied"] == 0


def test_seat_changing_account_is_refused(conn):
    """一个席位换了账号 = I2 已破。重放必须停下，而不是挑一个值继续。

    静默挑一个值会让越权在重放里消失，而那正是要查的东西。
    """
    add(conn, "r1", "reserve", account="a1")
    add(conn, "r2", "reserve", account="a2")
    with pytest.raises(event_log.EventLogError):
        event_log.replay(event_log.events(conn))


def test_unknown_action_is_refused(conn):
    add(conn, "r1", "reserve", action="teleport")
    with pytest.raises(event_log.EventLogError):
        event_log.replay(event_log.events(conn))


def test_missing_identifiers_are_refused(conn):
    with pytest.raises(event_log.EventLogError):
        event_log.append(conn, request_id="", kind="reserve", account_id="a",
                         seat="c-1", payload={}, at=1.0)
