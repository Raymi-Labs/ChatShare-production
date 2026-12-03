"""诊断日志的落盘与查询（方案 7.5、7.6）。

落盘形状：``LOG_DIR/events-YYYYMMDD.jsonl``，**一天一个文件**（UTC 日）。
一天一个文件是「跨轮转文件查询」这条要求的前提——旧系统的坑是只读当前那个文件，
然后得出「没有错误」的结论；用户来报障时正好落在昨天的文件里，就查不到了。

查询一律**跨全部保留期内的文件**（:meth:`Store.scan`），从最新往回读（:meth:`Store.scan_reverse`）
时用反向分块读，不把可能上百 MB 的文件整个读进内存。

不许进日志的清单（方案 7.6 约束一）：聊天正文、上游凭据、邮箱明文、Cookie、带参数的
完整网址。其中「凭据」是唯一能靠形状可靠识别的，所以它写成 :func:`leak_in` 自动检查；
其余三类靠调用方不往里塞（事件的字段是固定的，没有可塞正文的位置）。
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from chatshare import clock
from chatshare.errors import Denied

# 六种结局（设计 3.5）。**只有五种会落盘**：第六种「进行中」不是取值，
# 而是「还没有落任何结局」这件事本身——所以它在库里表现为「没有这一行」。
# 这五个字符串是**与注入脚本的约定**，必须和 ``chat.ENDINGS`` 字面一致
# （tests/rule/test_diagnostics.py 有一条测试守着，防止两处各自漂移）。
SEND_OUTCOMES: tuple[str, ...] = ("succeeded", "failed", "cancelled", "left", "unknown")

# 算不算故障（设计 7.4）。「已离开」既不计分子也不计分母：用户正常关页也会让
# 浏览器来不及上报，把它算成故障会让告警天天误报，然后大家就不看它了。
PROBLEM_OUTCOMES: frozenset[str] = frozenset({"failed", "unknown"})

# 记多少：正常请求只记摘要（一行、字段精简），失败与关键事件记完整（方案 7.6 约束二
# 的第一条，也是省磁盘最有效的一条）。
SUMMARY = "summary"
FULL = "full"
Level = Literal["summary", "full"]

# 「丢了多少」也要写进日志本身：写在内存里的计数重启就没了，而事后看日志的人
# 需要知道「这一段空白是没出事，还是日志被丢了」。
DROPPED = "dropped"

FILE_PREFIX = "events-"
FILE_SUFFIX = ".jsonl"

_DAY_FORMAT = "%Y%m%d"

# 凭据的形状检查。**查的是「名字后面跟着值」，不是词本身**：日志里写
# 「cookie 过期了」是正常的，写「Cookie: __Secure-next-auth...=xxx」才是泄漏。
# 旧系统的使用记录表里存过完整的上游登录凭据（平均 2776 字符、1507 行），
# 这条检查就是为了让那次的事不可能再发生。
_KEY = (r"[A-Za-z0-9_.\-]*(?:token|secret|password|cookie|authorization"
        r"|api[_-]?key|access[_-]?key)[A-Za-z0-9_.\-]*")
_LEAKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("凭据字段带值", re.compile(_KEY + r"\s*[\"']?\s*[:=]\s*[\"']?\s*\S", re.I)),
    ("Bearer 令牌", re.compile(r"\bbearer\s+\S", re.I)),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.")),
    ("带参数的完整网址", re.compile(r"https?://[^\s\"'<>]*\?[A-Za-z_][A-Za-z0-9_]*=")),
)


@dataclass(frozen=True)
class Event:
    """一条诊断事件。

    字段刻意是**固定且精简**的：没有「正文」「原始响应」这类自由文本位置，
    凭据和聊天正文就没有地方可塞。``detail`` 是给失败原因用的一句话。
    """

    kind: str                  # turn / request / browser / job
    at: int                    # 一律来自 clock.now()
    user_id: str = ""
    account_id: str = ""
    feature: str = ""          # chat / research / history / files，对应「是哪一类请求」
    outcome: str = ""          # 发送结局，取值见 SEND_OUTCOMES；其余事件类型另有一套取值
    reason: str = ""           # 失败原因（明确失败时才有）
    request_id: str = ""       # 每一个 HTTP 请求一个
    turn_id: str = ""          # 每一次发送消息一个（用户报障时复制的通常是它）
    elapsed_ms: int = 0
    detail: str = ""
    level: Level = FULL        # 由 budget 决定，生产方不用管
    sampled: bool = False      # 高频重复事件被采样了；写进日志，读的人要能看出来


@dataclass(frozen=True)
class RequestRow:
    """报障查询里的一条请求（第 7 章）。

    这是 ``ops/admin.py`` 里 ``RequestLog`` 协议要求的形状（字段与它逐个对应）。
    这里**不 import ops**：日志是比管理后台更下面的层，反过来依赖会让
    「改一处不知道碰坏哪里」。两边字段一致由测试守着（``test_行结构与报障查询的协议一致``）。
    """

    at: int
    feature: str
    outcome: str
    reason: str
    request_id: str


@dataclass(frozen=True)
class Coverage:
    """这段日志覆盖到哪一段、缺了多少（方案 7.6 约束三）。

    查询结果必须能说出「覆盖范围」和「丢了多少」——不写清楚，用户会把
    「查不到」当成「没发生」。
    """

    files: int
    oldest: int | None
    newest: int | None
    dropped: int               # 超预算丢掉的条数
    sampled: int               # 被采样而没写全的条数
    trimmed: int               # 超预算时降级成摘要（只留下「这次失败了」这个事实）的条数


def day(at: int) -> str:
    """事件属于哪一天（UTC）。文件名和保留期都按它算。"""
    return datetime.fromtimestamp(at, timezone.utc).strftime(_DAY_FORMAT)


def leak_in(text: str) -> str | None:
    """文本里有没有凭据一类的东西。有就返回是哪一类，没有返回 None。

    这是**写入口的闸门**，不是给测试看的工具函数：不合规的事件在入队前就被丢掉
    并计数（``pipeline.Stats.rejected``），永远不落盘。
    """
    for label, pattern in _LEAKS:
        if pattern.search(text):
            return label
    return None


def encode(event: Event) -> str:
    """一条事件 → 一行 JSON。摘要级别丢掉 detail（正常请求只记摘要）。

    凭据检查在这里做，是唯一的出口：能到这里就能落盘，所以拦截点只需要一个。
    """
    record: dict[str, object] = {
        "kind": event.kind,
        "at": event.at,
        "user_id": event.user_id,
        "account_id": event.account_id,
        "feature": event.feature,
        "outcome": event.outcome,
        "reason": event.reason,
        "request_id": event.request_id,
        "turn_id": event.turn_id,
        "elapsed_ms": event.elapsed_ms,
        "level": event.level,
    }
    if event.level == FULL and event.detail:
        record["detail"] = event.detail
    if event.sampled:
        record["sampled"] = True
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    found = leak_in(line)
    if found is not None:
        # 异常信息里**不带那一行**：把凭据写进异常，等于换个地方泄漏一次。
        raise Denied(f"诊断日志里不许出现{found}（kind={event.kind} at={event.at}）")
    return line


def dropped_line(*, at: int, counts: dict[str, int]) -> str:
    """「这一段丢了多少」也是日志里的一行（方案 7.6 约束二、三）。

    计数走 ``detail``：和别的记录共用同一组字段名，「丢了多少」不需要另立一张表，
    也不会在轮转时被切到另一个文件里——它和它描述的那些事件同一天。
    """
    record = {"kind": DROPPED, "at": at,
              "detail": json.dumps({k: v for k, v in sorted(counts.items()) if v},
                                   ensure_ascii=False)}
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def _decode(line: str) -> dict[str, object] | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None  # 进程被杀时最后一行可能只写了一半
    return record if isinstance(record, dict) else None


def _event(record: dict[str, object]) -> Event:
    def text(name: str) -> str:
        value = record.get(name)
        return value if isinstance(value, str) else ""

    def number(name: str) -> int:
        value = record.get(name)
        return int(value) if isinstance(value, (int, float)) else 0

    level: Level = SUMMARY if record.get("level") == SUMMARY else FULL
    return Event(kind=text("kind"), at=number("at"), user_id=text("user_id"),
                 account_id=text("account_id"), feature=text("feature"),
                 outcome=text("outcome"), reason=text("reason"),
                 request_id=text("request_id"), turn_id=text("turn_id"),
                 elapsed_ms=number("elapsed_ms"), detail=text("detail"),
                 level=level, sampled=bool(record.get("sampled")))


def _lines_reverse(path: Path, *, chunk: int = 1 << 16) -> Iterator[str]:
    """从文件尾往回读行。

    查「最近一条」不能把整个文件读进内存：按每日预算，一个文件可以有 200MB。
    """
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        tail = b""
        while position > 0:
            size = min(chunk, position)
            position -= size
            handle.seek(position)
            block = handle.read(size) + tail
            pieces = block.split(b"\n")
            tail = pieces.pop(0)
            for piece in reversed(pieces):
                if piece.strip():
                    yield piece.decode("utf-8", "replace")
        if tail.strip():
            yield tail.decode("utf-8", "replace")


class Store:
    """``LOG_DIR`` 下那堆 JSONL 文件。一天一个，保留 ``retain_days`` 天。"""

    def __init__(self, root: Path, *, retain_days: int) -> None:
        self.root = Path(root)
        self.retain_days = retain_days

    # ---------- 落盘 ----------

    def path_for(self, at: int) -> Path:
        return self.root / f"{FILE_PREFIX}{day(at)}{FILE_SUFFIX}"

    def append_many(self, lines: Sequence[str], *, at: int) -> int:
        """一批行落到 ``at`` 那天的文件里，返回写入的字节数（预算按它记账）。

        批量写：一次 open/write，不是一行一次。调用方是后台任务，不在请求路径上。
        """
        if not lines:
            return 0
        path = self.path_for(at)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = ("".join(f"{line}\n" for line in lines)).encode("utf-8")
        with path.open("ab") as handle:
            handle.write(payload)
        return len(payload)

    # ---------- 读 ----------

    def files(self) -> list[Path]:
        """保留期内的日志文件，日期升序。"""
        if not self.root.is_dir():
            return []
        found = []
        for path in self.root.glob(f"{FILE_PREFIX}*{FILE_SUFFIX}"):
            stamp = path.name[len(FILE_PREFIX):-len(FILE_SUFFIX)]
            if len(stamp) == 8 and stamp.isdigit():
                found.append(path)
        return sorted(found)

    def retained_days(self) -> int:
        return len(self.files())

    def day_size(self, at: int) -> int:
        """今天这个文件现在有多大。

        预算要按它起步：每日额度是**硬**预算，进程中途重启不能重新发一遍额度。
        """
        try:
            return self.path_for(at).stat().st_size
        except OSError:
            return 0

    def scan(self, *, since: int | None = None) -> Iterator[Event]:
        """**跨所有轮转文件**读事件，日期升序。

        ``since`` 只用来跳过整段落在窗口之前的文件，不是精确过滤——
        精确过滤由调用方做（每一行仍然带着 ``at``）。
        """
        floor = None if since is None else day(since)
        for path in self.files():
            stamp = path.name[len(FILE_PREFIX):-len(FILE_SUFFIX)]
            if floor is not None and stamp < floor:
                continue
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    record = _decode(line)
                    if record is not None:
                        yield _event(record)

    def scan_reverse(self) -> Iterator[Event]:
        """从最新往回读。查「最近一条」时用它，命中就能停。"""
        for path in reversed(self.files()):
            for line in _lines_reverse(path):
                record = _decode(line)
                if record is not None:
                    yield _event(record)

    def recent(self, user_id: str, *, limit: int, since: int | None = None) -> list[RequestRow]:
        """这个用户最近的请求，新的在前（``RequestLog`` 协议）。"""
        found = [event for event in self.scan(since=since)
                 if event.kind != DROPPED and event.user_id == user_id]
        return [RequestRow(event.at, event.feature, event.outcome, event.reason,
                           event.request_id or event.turn_id)
                for event in _newest_first(found)[:limit]]

    def owner_of(self, request_id: str) -> str | None:
        """请求号属于谁（``RequestLog`` 协议）。

        同时认 ``request_id`` 和 ``turn_id``：用户在使用记录里复制的那个编号，
        两次发送各是一个 turn，报障时拿的就是它。
        """
        if not request_id:
            return None
        for event in self.scan_reverse():
            if request_id in (event.request_id, event.turn_id):
                return event.user_id
        return None

    def by_account(self, account_id: str, *, since: int | None = None,
                   limit: int | None = None) -> list[Event]:
        """这个号的事件，新的在前。

        第 4、7 章那两个「同一个号 10 分钟内失败+未知超过 50%」的信号用它，
        所以按 ``at`` 倒序返回，调用方按窗口聚合即可。
        """
        found = [event for event in self.scan(since=since) if event.account_id == account_id]
        ordered = _newest_first(found)
        return ordered if limit is None else ordered[:limit]

    def dropped_counts(self, *, since: int | None = None) -> dict[str, int]:
        """这段时间里各类丢弃的总数（日志自己坏了的证据）。"""
        totals: dict[str, int] = {}
        for event in self.scan(since=since):
            if event.kind != DROPPED:
                continue
            for name, value in _drop_fields(event).items():
                totals[name] = totals.get(name, 0) + value
        return totals

    def coverage(self, *, since: int | None = None) -> Coverage:
        """覆盖范围与缺损（方案 7.6 约束三）。查询结果要能说清这两件事。"""
        oldest: int | None = None
        newest: int | None = None
        for event in self.scan(since=since):
            if event.kind == DROPPED:
                continue
            if oldest is None or event.at < oldest:
                oldest = event.at
            if newest is None or event.at > newest:
                newest = event.at
        floor = None if since is None else day(since)
        files = len([path for path in self.files()
                     if floor is None or path.name[len(FILE_PREFIX):-len(FILE_SUFFIX)] >= floor])
        counts = self.dropped_counts(since=since)
        return Coverage(files=files, oldest=oldest, newest=newest,
                        dropped=counts.get("dropped", 0), sampled=counts.get("sampled", 0),
                        trimmed=counts.get("trimmed", 0))

    # ---------- 清理 ----------

    def prune(self, *, at: int | None = None) -> int:
        """删掉超出保留期的日志文件，返回删了几个（方案 7.5：7 天）。

        删的只有诊断日志。业务账本在另一个库里，这里根本碰不到它——
        「日志再大也不能挤掉账本」这条靠两个家分开来保证，不靠这里小心。
        """
        moment = clock.now() if at is None else at
        cutoff = day(moment - (self.retain_days - 1) * clock.DAY)
        removed = 0
        for path in self.files():
            stamp = path.name[len(FILE_PREFIX):-len(FILE_SUFFIX)]
            if stamp < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        return removed


def _newest_first(found: list[Event]) -> list[Event]:
    """按时间倒序。同一秒内的两条按写入顺序倒过来——不然「新的在前」在秒内是反的。"""
    found.reverse()
    found.sort(key=lambda event: event.at, reverse=True)
    return found


def _drop_fields(event: Event) -> dict[str, int]:
    """丢弃记录里的计数。它借道 detail 传回来（``Event`` 没有多余的字段位）。"""
    try:
        payload = json.loads(event.detail or "{}")
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(k): int(v) for k, v in payload.items() if isinstance(v, (int, float))}
