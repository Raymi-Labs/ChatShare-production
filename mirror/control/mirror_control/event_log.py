"""账本事件日志与重放（Phase 2 · 任务 2.8）。

## 为什么需要它

不变量 I8 要求"账本可从事件日志重放出**一致**状态"。没有它，故障时只能看到
"当前状态不对"，却不知道是从哪一步开始不对、错了多少——2026-11-19 那 9 个
半小时里最难受的正是这一点：我们知道 400 很多，但不知道是哪一侧、从什么时候开始。

## 设计约束

1. **只追加**。事件一旦写入不可修改；改状态是写一条新事件，不是改旧的。
   （重放的前提是历史不可变。）
2. **序号单调**。`seq` 由存储分配，调用方不得自造——两个写入方各自造号会
   产生无法排序的历史，而无法排序的历史没法重放。
3. **确定性重放**。`replay` 是纯函数：同一组事件必须得到同一个状态。
   任何依赖"当前时间"或随机数的判断都不能进重放。
4. **幂等**。同一 `request_id` 重复追加只保留第一条（I7）。重试、超时重发
   都会产生重复事件，去重放在这一层，比每个调用方各写一遍可靠。

## 与现有账本的关系

本模块**不替换**现有的 `pb_leases` / `commerce_grants` 写入，而是在它们旁边
记录"发生了什么"。切换完成后，账本状态由重放校验（影子比对），差异必须为 0。
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id  TEXT    NOT NULL,
    kind        TEXT    NOT NULL,
    account_id  TEXT    NOT NULL,
    seat        TEXT    NOT NULL,
    payload     TEXT    NOT NULL,
    at          REAL    NOT NULL,
    UNIQUE (request_id, kind)
);
CREATE INDEX IF NOT EXISTS ledger_events_account ON ledger_events (account_id, seq);
"""


class EventLogError(RuntimeError):
    """事件日志自身的不一致。与业务错误区分：这个要告警，不是拒绝用户。"""


@dataclass(frozen=True)
class Event:
    seq: int
    request_id: str
    kind: str
    account_id: str
    seat: str
    payload: dict
    at: float


def install(conn: sqlite3.Connection) -> None:
    """建表。幂等——每次启动都可以调用。"""
    conn.executescript(SCHEMA)


def append(conn: sqlite3.Connection, *, request_id: str, kind: str, account_id: str,
           seat: str, payload: dict, at: float) -> int:
    """追加一条事件，返回其序号。

    同一 `(request_id, kind)` 重复追加**不报错也不新增**，返回已有的序号：
    重试是常态，把重复当成错误会让调用方在超时后不敢重发，反而更容易丢事件。
    """
    if not request_id or not kind:
        raise EventLogError("request_id and kind are required")
    existing = conn.execute(
        "SELECT seq FROM ledger_events WHERE request_id=? AND kind=?",
        (request_id, kind)).fetchone()
    if existing:
        return int(existing[0])
    try:
        cursor = conn.execute(
            "INSERT INTO ledger_events (request_id, kind, account_id, seat, payload, at)"
            " VALUES (?,?,?,?,?,?)",
            (request_id, kind, account_id, seat,
             json.dumps(payload, sort_keys=True, ensure_ascii=False), at))
    except sqlite3.IntegrityError as error:
        # 并发插入同一 request_id 的竞态：唯一约束挡住了第二个写入方。
        # 这不是错误，读回赢家的序号即可。
        row = conn.execute(
            "SELECT seq FROM ledger_events WHERE request_id=? AND kind=?",
            (request_id, kind)).fetchone()
        if row is None:
            raise EventLogError(f"unique violation without a winner: {error}") from None
        return int(row[0])
    return int(cursor.lastrowid)


def events(conn: sqlite3.Connection, *, since: int = 0,
           account_id: str | None = None) -> Iterator[Event]:
    """按序号升序读取事件。`since` 是**排他**的，便于从断点续读。"""
    sql = ("SELECT seq,request_id,kind,account_id,seat,payload,at"
           " FROM ledger_events WHERE seq>?")
    args: list[object] = [since]
    if account_id is not None:
        sql += " AND account_id=?"
        args.append(account_id)
    sql += " ORDER BY seq"
    for seq, request_id, kind, account, seat, payload, at in conn.execute(sql, args):
        try:
            decoded = json.loads(payload)
        except (TypeError, ValueError) as error:
            # 无法解析的历史不能让重放"跳过"——跳过会让重放出的状态与真实
            # 状态悄悄不同，而这正是 I8 要防的事。
            raise EventLogError(f"event {seq} payload is not JSON: {error}") from None
        yield Event(seq=int(seq), request_id=request_id, kind=kind,
                    account_id=account, seat=seat, payload=decoded, at=float(at))


def replay(events_in: Iterable[Event]) -> dict[str, dict]:
    """把事件重放成"每个席位当前的样子"。

    纯函数：同样的输入永远得到同样的输出。任何需要"现在几点"的判断都不能
    进这里——那样重放结果就会随重放时刻变化，无法用于对账。
    """
    state: dict[str, dict] = {}
    for event in events_in:
        seat = state.setdefault(event.seat, {
            "seat": event.seat, "account_id": event.account_id,
            "occupied": 0, "last_seq": 0})
        if seat["account_id"] != event.account_id:
            # 一个席位换了账号，说明 I2 已经被破坏。重放拒绝继续，而不是
            # 挑一个"看起来对"的值继续算。
            raise EventLogError(
                f"seat {event.seat} changed account "
                f"{seat['account_id']} -> {event.account_id} at seq {event.seq}")
        action = event.payload.get("action")
        if action == "reserve":
            seat["occupied"] += 1
        elif action == "release":
            seat["occupied"] = max(0, seat["occupied"] - 1)
        elif action is not None:
            raise EventLogError(f"unknown action {action!r} at seq {event.seq}")
        seat["last_seq"] = event.seq
    return state
