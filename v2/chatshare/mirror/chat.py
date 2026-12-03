"""发送链路：准入、结局与扣次（方案 3.5、PRD 05）。

一条发送要经过三件事，顺序不能换：

  1. **准入**：先看这个用户还有没有体验次数，再向闸口申请放行。
     闸口拒绝（冷却中、这个号上已经有 2 条在生成）就原样抛出，用户看到的是
     「几点可以再试」，不是 500。
  2. **转发**：由上游那一层做，本层不碰网络。
  3. **结算**：把结局落库、按结局扣次、把生成出来的文件登记给这个人。

**结局六种，判定以浏览器看到的为准**（设计 3.5、第 7 章）：

  成功      页面显示出非空回复
  明确失败  知道原因的失败，包括空回复（PRD：「任何失败都不能留下一条空白回复」）
  用户取消  用户点了停止
  已离开    页面被关掉或切走了 —— **不计入故障**
  未知      页面还开着但超时没有结局 —— **这才是真卡住**
  进行中    还没结论。它不是一个结局，而是「还没有落任何结局」这件事本身

「已离开」是专门加的一种：用户正常关页会让浏览器来不及上报，如果都算「未知」，
告警会被正常行为淹没，天天误报。

**扣次**：一次成功的生成扣一次，turn_id 保证不重复扣，失败不扣（PRD 06）。
付费席位的用户不扣——他用的是号上的额度，体验次数留着。

结局由浏览器的注入脚本上报（`record_outcome`）：服务端只知道「连接正常结束」，
而实测里有 8/105 次服务端记了完整结束、浏览器却没显示文字（quota-reality 第一节）。
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Literal

from chatshare import clock
from chatshare.commerce import benefits, credits, entitlements
from chatshare.db import Db
from chatshare.diagnostics import pipeline as diagnostics
from chatshare.diagnostics.store import Event
from chatshare.errors import Denied, NotFound
from chatshare.mirror import files
from chatshare.upstream.gate import Gate, Kind, Lease, Outcome

# 五种终局。第六种「进行中」= 还没有终局，所以它不是这里的一个取值。
# 这五个字符串是**与注入脚本的约定**（inject.py 的 report(outcome, detail)）。
Ending = Literal["succeeded", "failed", "cancelled", "left", "unknown"]

ENDINGS: frozenset[str] = frozenset({"succeeded", "failed", "cancelled", "left", "unknown"})

# 扣次口径：普通回复与深度研究都按 1 次算（PRD 06）。它同时决定闸口的请求类别，
# 见 _gate_kind。
SendKind = Literal["chat", "research"]

# 结局 → 闸口的记账口径。**这里是闸口的账，不是业务统计的账**
#（业务统计看诊断日志里 kind='turn' 的 outcome——它已经搬到那里了）。
#
#   succeeded  → ok：页面显示出非空回复，是「这个号现在能出话」的直接证据
#   cancelled  → network_error：取消时我们并没有拿到完整结果，不足以证明号是好的。
#                记成 ok 会把别的请求刚设上的冷却清掉（gate._on_success 会重置状态卡），
#                那正是「冷却期内别去敲上游」这条硬约束要防的事。
#                取消本身如实记在结局行里，不会丢。
#   left       → network_error：页面已离开，结果不可知。**不计入故障**是靠结局行区分的，
#                不是靠这一格——闸口只关心「能不能据此判断这个号的健康」。
#   unknown    → network_error：同上，超时没有结局，同样不足以判断号的健康。
_VERDICT: dict[str, str] = {
    "succeeded": "ok",
    "cancelled": "network_error",
    "left": "network_error",
    "unknown": "network_error",
}


@dataclass(frozen=True)
class Send:
    """一次发送的固定身份。"""

    user_id: str
    owner_id: str  # 归属键：付费与试用用户是 user_id，Free 是挂载身份的摘要
    account_id: str
    turn_id: str  # 每次发送一个（PRD 7.7 的 turn），扣次靠它防重复
    kind: SendKind = "chat"  # 既决定扣次口径（chat / research），也决定闸口的类别


@dataclass(frozen=True)
class Report:
    """浏览器看到的结局。

    `status` / `retry_after` 是上游给的状态码与等待秒数，失败时要带上——
    闸口要靠它们区分「这个号被限流了」（冷却、计数）和「这一次没成」（只记事件）。
    流式响应中断时保留已生成的部分，报 `failed` + detail「回复中断」（PRD Q50）。

    `uploads` 是**随这条消息送达上游**的附件个数，不是用户点了几个附件：
    实测（V2-image-upload-quota.md）扣次发生在文件送达到上游之后，只上传不发送
    的那一次读数不动。所以计数点在这里，也只在送达时计。
    """

    ending: Ending
    detail: str = ""
    status: int | None = None
    retry_after: int | None = None
    file_ids: tuple[str, ...] = ()
    uploads: int = 0


@dataclass
class Attempt:
    """一次已放行的生成。还没结算，对外就是「进行中」。"""

    send: Send
    lease: Lease
    metered: bool


@dataclass(frozen=True)
class Settlement:
    ending: Ending
    charged: bool
    remaining: int | None  # 扣完之后的余额；没扣次时为 None
    files: int  # 新登记的文件数


# ---------------------------------------------------------------------------
# 准入
# ---------------------------------------------------------------------------

# 进行中的生成：turn_id → Attempt。**进程内**，和闸口的在途计数同一个道理：
# 在途请求随进程一起消失，重启之后没有「进行中」可言（方案 1.6）。
# 浏览器的结局上报是另一个 HTTP 请求（页面里的脚本发出来的），靠它把结局接上。
_open: dict[str, Attempt] = {}


def _metering(conn: sqlite3.Connection, send: Send, now: int) -> tuple[str, bool, int]:
    """这一次发送要不要扣体验次数，以及现在的余额。

    付费席位的用户用的**是号上的额度**，余额留着（PRD 06：1 次 = 1 条成功的
    Plus 回复；付费期间用不上就放着，不排队）。Free 号上的回复不算 Plus 回复，也不扣。
    其余（试用、拿着签到与邀请发的次数的用户）按次扣。
    """
    row = conn.execute("SELECT plan_type FROM accounts WHERE account_id=?",
                       (send.account_id,)).fetchone()
    paid = bool(entitlements.active_on(conn, send.user_id, now))
    return str(row["plan_type"] if row else ""), paid, credits.balance_on(conn, send.user_id, now)


async def open_attempt(db: Db, gate: Gate, send: Send) -> Attempt:
    """申请一次生成。被拒绝时不占任何资源。

    闸口的 Cooling 原样抛出（它带着明确的「几点可以再试」，不是 ChatShareError）——
    上层要据实告诉用户，而不是包装成 500 或空成功。
    """
    now = clock.now()
    plan, paid, balance = await db.run_read(lambda conn: _metering(conn, send, now))
    # 「按次扣」只发生在 Plus/Pro 号上。号不存在时 plan 是空串，这里不拦——
    # 紧接着的闸口会以 AccountUnavailable 把它挡下，那才是准确的报错。
    metered = plan in ("plus", "pro") and not paid
    if metered and balance <= 0:
        raise Denied("体验次数已用完")

    lease = await gate.acquire(send.account_id, _gate_kind(send), user_id=send.user_id)
    attempt = Attempt(send=send, lease=lease, metered=metered)
    _open[send.turn_id] = attempt
    return attempt


def _gate_kind(send: Send) -> Kind:
    """闸口的请求类别。**深度研究不占那 2 条并发**（PRD Q55：「深度研究另算」），
    所以它按 research 类出门——闸口的每用户上限只对 generate 生效。
    """
    return "research" if send.kind == "research" else "generate"


async def record_outcome(db: Db, owner_id: str, body: bytes) -> dict:
    """结算一次由**浏览器上报**的发送结局。

    上报来自用户的浏览器，所以输入按不可信处理：编号与结局先过名单，
    不合格的上报不改动任何状态（注入脚本发的是 beacon，读不到响应，
    给它一个 500 只会让日志变脏）。

    同一个 turn 报两次是正常的（页面切走又关闭），只有第一次会结算。
    """
    payload = _json_object(body)
    turn_id = payload.get("turn_id")
    ending = payload.get("outcome")
    detail = payload.get("detail")
    # `isinstance` 两个都要：不检查 ending 的类型时，一个数组值会让 `in ENDINGS`
    # 直接抛 TypeError（浏览器是我们的输入源，不是可信调用方）。
    if not isinstance(turn_id, str) or not 0 < len(turn_id) <= 64 \
            or not isinstance(ending, str) or ending not in ENDINGS:
        return {"recorded": False, "reason": "上报内容不合法"}

    attempt = _open.get(turn_id)
    if attempt is None:
        return {"recorded": False, "reason": "没有这次生成，或已经结算过"}
    if attempt.send.owner_id != owner_id:
        # 别人的和不存在，对外表现必须一样——否则编号可以被拿来试探
        # 「有没有这次生成」（同 history.locate 的做法）。
        raise NotFound("没有这次生成")

    settlement = await settle(db, attempt, Report(
        ending, detail if isinstance(detail, str) else ""))
    return {"recorded": True, "ending": settlement.ending, "charged": settlement.charged,
            "remaining": settlement.remaining}


def _json_object(body: bytes) -> dict:
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


# ---------------------------------------------------------------------------
# 结算
# ---------------------------------------------------------------------------

def gate_outcome(report: Report) -> Outcome:
    """结局 → 闸口的记账。五条终局每一条都有明确去处。"""
    if report.ending == "failed":
        if report.status == 429:
            return Outcome("rate_limited", detail=report.detail, retry_after=report.retry_after,
                           status=429)
        if report.status in (401, 403):
            return Outcome("auth_failed", detail=report.detail or str(report.status),
                           status=report.status)
        # 空回复也落在这里：上游回了 200 却没给文字。这是**这一次**没成，不是这个号病了
        # ——把它记成 429 会把一个好号冷却掉（client.classify 刻意不判的也是这一类）。
        return Outcome("upstream_error", detail=report.detail, status=report.status)
    return Outcome(_VERDICT[report.ending], detail=report.detail, status=report.status)


async def settle(db: Db, attempt: Attempt, report: Report) -> Settlement:
    """一次发送到此结束：放掉租约、扣次、登记文件、落结局。

    结局行**最后**写：它要把扣次的结果一起记进去，而扣次只有「余额被别人先扣走」
    这一种可预期的失败（见下），其余异常本来就该炸出来。
    """
    now = clock.now()
    send = attempt.send
    # 结算只能发生一次：浏览器报一次、服务端可能又报一次，第二次不该再记一行。
    _open.pop(send.turn_id, None)

    # 1) 先把号那边的账结掉。租约不能拖：它占着这个用户的 2 条并发之一。
    await attempt.lease.release(gate_outcome(report))

    # 2) 一次成功的生成扣一次。turn_id 是主键，同一次发送重复结算只扣一次。
    charged = False
    remaining: int | None = None
    note = ""
    if attempt.metered and report.ending == "succeeded":
        try:
            charge = await credits.consume(db, user_id=send.user_id, turn_id=send.turn_id,
                                           kind=send.kind, now=now)
            charged, remaining = True, charge.remaining
        except Denied:
            # 同一个用户的两条生成（闸口允许 2 条）同时结束，余额被先结束的那条扣光。
            # 回复已经交给用户了，收不回来，所以据实记「扣不到」，不补扣、不报错。
            note = "扣次失败：余额不足"

    # 3) 生成出来的文件必须登记给发起这次生成的人。漏这一处，图片就对同车所有人可见
    #    （上游的下载地址只认账号、不认人）。
    registered = await files.register_generated(db, send.owner_id, send.account_id,
                                                list(report.file_ids))

    # 4) 邀请奖励：好友**第一次真的聊成了**才发（方案 5.6）。
    #
    #    放在这里的理由是「这里是全系统唯一知道『成功了』的地方」。
    #    早于这一步发（比如验证邮箱就发）等于只需要一个一次性邮箱就能刷；
    #    晚于这一步发（比如靠后台任务轮询）要额外判断「他到底成功过没有」。
    #    `activate` 自己幂等（`uniq_credit_grant` 兜住），重复调用不会多发；
    #    没有待领的邀请时它只做一次索引查找就返回 None——那是常态，不是错误。
    if report.ending == "succeeded":
        await benefits.activate(db, send.owner_id, now=now)

    # 5) 结局写进**诊断日志**（另一个家，7 天），不再写 health_events。
    report_outcome(send, report, now, note)
    return Settlement(ending=report.ending, charged=charged, remaining=remaining,
                      files=registered)


def report_outcome(send: Send, report: Report, now: int, note: str = "") -> None:
    """把结局交给诊断日志。

    **这一段原来写的是 ``health_events``**，那是主库里的永久表，和业务账本同一个家。
    发送结局是「录像」不是「账本」（方案 7.5）：7 天前那一次发送的细节查不到不影响
    任何人；而留在永久表里，每一次聊天都会在账本上留一行、而且永远不会被清理。
    两个保留期不同，就不能放一张表。

    号那边的记账**不受影响**：上面 ``lease.release(gate_outcome(report))`` 已经按结局
    更新了状态卡，闸口也照旧在 ``health_events`` 里留下自己的一行（kind 是闸口的请求
    类别）。这里搬走的只是「这次发送的结局」这一份业务统计。

    写是同步的、只入内存队列：写盘由诊断层的后台任务批量做，请求流水线不等它。

    **要点必须写在 ``reason`` 里，不能只写 ``detail``。** 预算会把一般的成功发送
    降级成摘要，而摘要**只丢 ``detail``、留下 ``reason``**（见
    `diagnostics/budget.py`）。把「送出了几个附件」只放 detail，等于在绝大多数
    情况下（成功是常态）把它裁掉了——而那个数正是核对「扣次按送达计」要用的。
    """
    parts = [part for part in (report.detail, note) if part]
    if report.uploads:
        parts.append(f"uploads={report.uploads}")
    reason = " ".join(parts)[:200]
    diagnostics.emit(Event(
        kind="turn",
        at=now,
        user_id=send.user_id,
        account_id=send.account_id,
        feature=send.kind,
        outcome=report.ending,
        reason=reason,
        turn_id=send.turn_id,
        detail=reason,
    ))


# ---------------------------------------------------------------------------
# 响应里的文件编号
# ---------------------------------------------------------------------------

_FILE_KEYS = frozenset({"file_id", "file_ids", "asset_pointer"})
_FILE_LIST_KEYS = frozenset({"files", "attachments"})
# 上游指向文件的三种写法：asset_pointer 带 scheme，附件与图片不带
_SCHEME = re.compile(r"^(?:file-service|sediment|file|blob)://")


def file_ids_in(payload: object) -> tuple[str, ...]:
    """从生成响应里取出文件编号，拿去登记。

    见过的形状：图片走 `asset_pointer`（`file-service://file-…`），附件走
    `metadata.attachments[].id`，工具产出走 `files[].id`，个别接口用 `file_id(s)`。
    没见过的形状一律不登记——下载路径是**默认拒绝**的（files.assert_owned），
    漏登记的文件取不到，方向是安全的；反过来猜着登记才会错放。
    """
    found: list[str] = []

    def take(value: object) -> None:
        if isinstance(value, str):
            cleaned = _SCHEME.sub("", value.strip())
            if cleaned:
                found.append(cleaned)
        elif isinstance(value, list):
            for item in value:
                take(item)

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _FILE_KEYS:
                    take(value)
                elif key in _FILE_LIST_KEYS and isinstance(value, list):
                    for entry in value:
                        if isinstance(entry, dict):
                            take(entry.get("id"))
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return tuple(dict.fromkeys(found))  # 去重、保序
