"""服务状态页（``/status``）：组件状态 + 事件时间线 + 订阅渠道（``INTERFACE_DESIGN.md`` §3.8）。

对本品类，「我们还活着」是最高价值的一条信息 —— 用户进不去聊天时第一个要问的就是
「是不是你们挂了」。所以这一页有三条硬要求：

1. **公开可读**（§3.0 把它列在公开区）。站点看起来坏掉的那一刻，这一页必须打得开；
   要登录才能看的状态页等于没有。
2. **只报事实**。没有监控系统就没有可用率、耗时、SLA 这类数字 —— 这里一个都不出现
   （§3.8 的最小实现是「静态页 + 手工更新」）。组件状态全部来自现场探测：
   本页渲染成功、账户与订单库可读、订单对账任务的配置与审计库里最近一次**有处置**的
   运行。探测失败就照实报「不可用」，页面本身照常渲染（见 :func:`_probe_components`）。
3. **不承诺恢复时刻**。倒计时与等待时间一律表述为「最早可重试时间」，状态页只写
   **已经发生**的事件；「预计 X 分钟后恢复」这种话不写在这里，也不写进时间线。

运维维护方式：往 :data:`_EVENTS` 追加一条 ``{"date", "kind", "title", "body"}``
即可，页面按日期倒序渲染（新在前），空列表会渲染成解释性空状态而不是一片空白。

客服入口不在这里 —— 全站只有 ``/help`` 一个落点（本轮锁定「客服与通知仅站内」），
本页只负责把「是不是线路/服务的问题」说清楚，再把人送回 ``/help``。
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional, Sequence

from fastapi import Request
from fastapi.responses import HTMLResponse

from app import app
from gateway.user import _render_with_csrf
import utils.audit as audit
import utils.configs as configs
import utils.store as store
from utils.Logger import logger

# 组件状态。语义与 §2.3 的形状系统一一对应，模板里由形状 + **文字**同时承载
# （§3.12：状态不能只靠颜色）。这里只列本页**探测得到**的状态：形状表里还有
# 「排队」「熔断」这类，本页没有能产生它们的探测，就不摆一个永远不会出现的词。
#   ok 正常 / enabled 已启用 / down 不可用 / off 未启用 / unknown 未知
STATE_OK = "ok"
STATE_ENABLED = "enabled"
STATE_DOWN = "down"
STATE_OFF = "off"
STATE_UNKNOWN = "unknown"

_STATE_TEXT = {
    STATE_OK: "正常",
    # 「已启用」与「正常」分开：后台任务的配置是**观察到的事实**，而它是否真的跑过
    # 只能从审计记录里看。配置开着就说「已启用」，不说「正常」—— 没有证据的词不用。
    STATE_ENABLED: "已启用",
    STATE_DOWN: "不可用",
    STATE_OFF: "未启用",
    STATE_UNKNOWN: "未知",
}

# 对账任务在审计库里留下的动作名（见 ``utils.payment_reconcile._record_run``）。
# 它只在**一轮真的改变了什么**时落库，因此这份数据回答的是「最近一次有处置的运行」，
# 不是心跳；页面文案必须按这个口径写，不能把它说成「任务最近一次成功」。
_RECONCILE_ACTION = "payment.reconcile_run"
_RECONCILE_SCAN = 200

# 事件时间线（运维手工维护，新条目追加到末尾即可，渲染时按日期倒序）。
#
# 只写**已经发生**且用户看得见的服务事件。三条不写：
#   * 未发生的事（计划中的维护写在发生之后）；
#   * 恢复时刻与倒计时（「预计 17:30 恢复」——做不到的承诺比不写更糟）；
#   * 任何账号 / 订单 / 号池标识（这是公开页）。
_EVENTS: Sequence[Dict[str, str]] = (
    {
        "date": "2026-09-15",
        "kind": "上线",
        "title": "帮助中心与服务状态页上线",
        "body": "帮助中心补齐 7 条高频问答（进入、不可用、付款、退款、到期、官网、安全）；"
                "服务状态页开始公布组件状态与这份事件时间线。",
    },
)


def _fmt_local(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts)))


def _component(key: str, name: str, state: str, detail: str, basis: str) -> Dict[str, str]:
    """一行组件状态：名字 + 状态 + 依据。

    ``basis`` 是「这个状态是怎么看出来的」，与状态本身分开写 —— 只给一个圆点和
    「正常」两个字，出问题时用户没有任何可以复述给客服的信息。
    """
    return {"key": key, "name": name, "state": state,
            "state_text": _STATE_TEXT.get(state, _STATE_TEXT[STATE_UNKNOWN]),
            "detail": detail, "basis": basis}


def _probe_site(now: int) -> Dict[str, str]:
    """站点与页面服务：本页渲染成功这件事本身就是证据。

    这一项永远是「正常」—— 如果它不正常，用户看到的不会是这一页。
    """
    return _component(
        "site", "站点与页面服务", STATE_OK,
        "页面服务可用：本页就是由运行中的实例渲染出来的。",
        f"本页渲染时刻 {_fmt_local(now)}",
    )


def _probe_database() -> Dict[str, str]:
    """账户与订单库：一次可失败的真实读取。

    ``strict=True`` 是刻意的：``get_meta`` 的宽松模式会把「读不出来」和「没有这个键」
    都变成 ``None``，那样这一项就永远报正常了 —— 状态页上最糟的失败是**探测本身
    把失败吞掉**。

    读到的是什么只进「依据」一列，不改变状态：读得到就是可用。``migrated`` 是
    JSON→SQLite 那次一次性迁移的标记，全新部署没有它是**正常**的 —— 拿它当健康
    判据会把一个刚装好的实例报成故障。
    """
    try:
        schema = store.get_meta("migrated", strict=True)
    except Exception as exc:
        logger.error(f"[status] account store probe failed: {exc}")
        return _component(
            "database", "账户与订单数据库", STATE_DOWN,
            "读取账户与订单库失败。订单、权益与会话都可能受影响；这不是你的操作问题，"
            "不需要重复下单或重复付款。",
            "现场读取失败，已记入日志",
        )
    marker = "结构标记已写入" if schema == "1" else "结构标记未写入（全新部署）"
    return _component(
        "database", "账户与订单数据库", STATE_OK,
        "账户、订单与权益数据可读取。",
        f"现场读取成功，{marker}",
    )


def _last_reconcile_at() -> Optional[int]:
    """审计库里最近一次**有处置**的对账运行时间；没有记录返回 None。"""
    try:
        events = audit.recent(limit=_RECONCILE_SCAN)
    except Exception as exc:  # audit.recent 自己吞异常，这里兜的是签名变化之类的意外
        logger.error(f"[status] audit read for reconcile probe failed: {exc}")
        return None
    for event in events:
        if event.get("action") == _RECONCILE_ACTION:
            return int(event.get("at") or 0) or None
    return None


def _probe_reconcile() -> Dict[str, str]:
    """订单对账任务：报配置事实 + 审计库里能看到的处置记录。

    两件事都必须是**观察到的**：配置开没开是事实，「最近一次有处置的运行」来自审计库。
    状态文字因此是「已启用」而不是「正常」—— 这一项的存在意义是让「钱到了但单没开」
    这类问题有个能被看见的地方，那就不能用一个没有证据的形容词把话说满。
    """
    if not getattr(configs, "payment_reconcile_enabled", False):
        return _component(
            "reconcile", "订单对账任务", STATE_OFF,
            "本部署未开启定时对账：支付到账以渠道回调为准，回调丢失的订单需要人工核对。",
            "配置项报告未启用",
        )
    last = _last_reconcile_at()
    if last:
        return _component(
            "reconcile", "订单对账任务", STATE_ENABLED,
            "定时对账已启用，会自动收口超时未支付与渠道侧已到账的订单。",
            f"最近一次有处置的运行 {_fmt_local(last)}（运营审计库）",
        )
    return _component(
        "reconcile", "订单对账任务", STATE_ENABLED,
        "定时对账已启用。审计库里还没有处置记录 —— 没有记录表示没有需要处置的订单；"
        "这一项只报观察到的处置，不报心跳。",
        "配置项报告已启用；审计库中无处置记录",
    )


def _probe_components(now: int) -> List[Dict[str, str]]:
    """现场探测全部组件。任何一项探测抛异常都只降级它自己，不影响这一页的渲染。"""
    probes = (
        lambda: _probe_site(now),
        _probe_database,
        _probe_reconcile,
    )
    rows: List[Dict[str, str]] = []
    for probe in probes:
        try:
            rows.append(probe())
        except Exception as exc:  # 探测写错也不该让状态页变成 500
            logger.error(f"[status] component probe failed: {exc}")
            rows.append(_component("unknown", "组件探测", STATE_UNKNOWN,
                                   "这一项的探测没有跑完，状态未知。",
                                   "探测过程报错，已记入日志"))
    return rows


def _timeline() -> List[Dict[str, str]]:
    """事件时间线，新在前。``date`` 按 ISO 形态排序即可（同一天内按录入顺序倒序）。"""
    items = [dict(item) for item in _EVENTS if (item or {}).get("date")]
    items.sort(key=lambda item: str(item.get("date")), reverse=True)
    return items


@app.get("/status", response_class=HTMLResponse)
async def status_page(request: Request):
    """服务状态页（公开）。

    不读会话是有意的：会话过期、账号受限、还没登录的人，都在这一页的目标读者里
    （§3.0 公开区）。因此这一页也不带任何账号信息 —— 它说的是服务，不是某个人。
    """
    now = int(time.time())
    ctx = {
        "nav_active": "status",
        "rendered_at": _fmt_local(now),
        "components": _probe_components(now),
        "events": _timeline(),
    }
    return _render_with_csrf(request, "status.html", ctx)
