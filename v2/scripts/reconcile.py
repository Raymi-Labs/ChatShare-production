#!/usr/bin/env python3
"""迁移对账：逐用户核对，输出人能看的报告。

规格：`docs/prd-v2/11-cutover-acceptance.md`（「权益不缩水怎么检查」）、
      `docs/design-v2/10-cutover.md` 10.4。

对账**不重跑迁移**，而是把老库和新库各自读一遍再比。所有老侧的值都来自老库
本身（到期时间仍然调老系统的 `tier_expiry`，和迁移用的是同一个来源），
新侧的值来自新库。两侧独立取值，才有对账的意义。

付费用户要逐项核对的（10.4）：

    * 到期时间**不早于**迁移前（这里要求严格相等：迁移不重算，就该一模一样）
    * 车型不变
    * 仍绑定原来的上游号
    * 旧对话能打开（可写 / 只读 / 不可用的条数一致）
    * 订单、支付记录、补时记录一条不少，金额一致
    * 「已付款、等待分配」的订单数为 0

非付费用户按 Q88 只核对两件事：每人都有 10 次体验（7 天有效）、没有人被当错身份。

输出里不出现邮箱明文（PRD 11：失败明细里不出现邮箱明文），用 SHA-256 前 8 位。

用法：

    .venv/bin/python scripts/reconcile.py \\
        --source ../work/quota-discovery/production-copy.db \\
        --target work/migration-drill/chatshare.db

退出码：0 = 全部通过；1 = 有失败项（付费用户任何一条不满足就不能切换）。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from typing import Any

V2_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))
if str(V2_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(V2_ROOT / "scripts"))

from chatshare import config  # noqa: E402
from chatshare.commerce import credits, offers  # noqa: E402
from migrate_from_v1 import (  # noqa: E402
    MIGRATE_TAG, REPO_ROOT, V1Probe, chat_owner_key, classify_paid_users, mask,
    open_source, read_optional, rows, vehicle_of,
)


@dataclass
class Check:
    name: str
    ok: bool
    old: Any = None
    new: Any = None
    detail: str = ""
    # 有些项左右两边本来就不同形（布尔 vs 编号、不等式），比的是「结论是否成立」，
    # 不是「两个值是否相等」。这类用 `vs` 呈现，免得读的人以为对不上。
    comparable: bool = True

    def render(self) -> str:
        mark = "OK " if self.ok else "FAIL"
        line = f"    [{mark}] {self.name}"
        if self.old is not None or self.new is not None:
            joiner = ("=" if self.old == self.new else "≠") if self.comparable else "vs"
            line += f"：老 {self.old} {joiner} 新 {self.new}"
        if self.detail:
            line += f"  {self.detail}"
        return line


@dataclass
class Report:
    sections: list[str] = field(default_factory=list)
    passed: int = 0
    failed: int = 0
    failures: list[str] = field(default_factory=list)

    def line(self, text: str = "") -> None:
        self.sections.append(text)

    def check(self, check: Check) -> None:
        self.line(check.render())
        if check.ok:
            self.passed += 1
        else:
            self.failed += 1
            self.failures.append(f"{check.name}：老 {check.old!r} / 新 {check.new!r} {check.detail}")

    def text(self) -> str:
        return "\n".join(self.sections)


# ============================================================
# 老库侧的事实
# ============================================================

class OldSide:
    """老库（只读）+ 老系统计算函数。"""

    def __init__(self, conn: sqlite3.Connection, probe: Any, at: int) -> None:
        self.conn = conn
        self.probe = probe
        self.at = at
        self.auth = rows(conn, "SELECT * FROM user_auth")
        self.by_email = {r["email"]: r for r in self.auth}
        self.accounts = {r["account_id"] for r in rows(conn, "SELECT account_id FROM accounts")}
        self.tokens = {r["token"]: r["account_id"]
                       for r in rows(conn, "SELECT token, account_id FROM accounts")}
        self.seats = {r["entitlement_id"]: r for r in read_optional(conn, "entitlement_seats")}
        self.orders = rows(conn, "SELECT * FROM orders")
        self.receipts = {r["order_id"] for r in read_optional(conn, "payment_receipts")}
        self.ops = read_optional(conn, "admin_entitlement_operations")
        self.conversations = rows(conn, "SELECT * FROM conversations")
        self.images: dict[str, dict[str, Any]] = {}

    def resolve_account(self, raw: str) -> str | None:
        if not raw:
            return None
        return raw if raw in self.accounts else self.tokens.get(raw)

    def build_image(self) -> None:
        """每个用户在老库里的样子。"""
        paid, excluded = classify_paid_users(_CtxShim(self.conn, self.probe, self.at))
        for user in self.auth:
            uid = user["user_id"]
            image: dict[str, Any] = {
                "user": user, "orders": [], "receipts": 0, "conversations": [],
                "entitlements": [], "paid": False,
            }
            self.images[uid] = image
        for order in self.orders:
            owner = self.by_email.get((order.get("email") or "").lower())
            if owner is not None:
                self.images[owner["user_id"]]["orders"].append(order)
                if order["order_id"] in self.receipts:
                    self.images[owner["user_id"]]["receipts"] += 1
        for uid, info in paid.items():
            image = self.images[uid]
            image["paid"] = True
            image["tier"] = info["tier"]
            image["expiry"] = info["expiry"]
            image["source_order_id"] = info["source_order_id"]
            image["vehicle"] = vehicle_of(info["order"])
            seat = info["seat"] or {}
            image["seat_account"] = self.resolve_account(str(seat.get("account_id") or ""))
            image["generation"] = int(seat.get("generation") or 1)
            image["entitlement_id"] = info["entitlement_id"]
            image["period_days"] = (info["order"].get("duration_seconds") or 0) // 86400
        self.excluded_entitlements = excluded

    def conversations_of(self, uid: str) -> list[dict]:
        """这个用户的对话（归属键还原方式和迁移一致）。"""
        keymap: dict[str, str] = {}
        for other in self.auth:
            for eid in self.probe.owner_eids():
                keymap[chat_owner_key(other["user_id"], eid)] = other["user_id"]
        for ent in read_optional(self.conn, "user_entitlements"):
            keymap[chat_owner_key(ent["user_id"], ent["entitlement_id"])] = ent["user_id"]
        by_seed = {r["seed"]: r["user_id"] for r in self.auth}
        out = []
        for conv in self.conversations:
            key = str(conv.get("seed") or "")
            owner = keymap.get(key) or by_seed.get(key)
            if owner == uid:
                out.append(conv)
        return out


class _CtxShim:
    """`classify_paid_users` 只用到 src / probe / at 三样东西。"""

    def __init__(self, src: sqlite3.Connection, probe: Any, at: int) -> None:
        self.src = src
        self.probe = probe
        self.at = at


# ============================================================
# 新库侧的事实
# ============================================================

class NewSide:
    def __init__(self, conn: sqlite3.Connection, at: int) -> None:
        self.conn = conn
        self.at = at
        self.users = {r["user_id"]: r for r in rows(conn, "SELECT * FROM users")}
        self.by_email = {r["email"]: r["user_id"] for r in rows(conn, "SELECT * FROM users")}
        self.entitlements = rows(conn, "SELECT * FROM entitlements")
        self.seats = rows(conn, "SELECT * FROM seats")
        self.compensations = rows(conn, "SELECT * FROM compensations")
        self.orders = rows(conn, "SELECT * FROM orders")
        self.receipts = {r["order_id"]: r for r in rows(conn, "SELECT * FROM payment_receipts")}
        self.accounts = {r["account_id"]: r for r in rows(conn, "SELECT * FROM accounts")}
        self.cards = {r["account_id"]: r for r in rows(conn, "SELECT * FROM state_cards")}
        self.credits = rows(conn, "SELECT * FROM credit_entries")
        self.conversations = rows(conn, "SELECT * FROM conversations")

    def entitlements_of(self, uid: str) -> list[dict]:
        return [e for e in self.entitlements if e["user_id"] == uid]

    def active_seat_of(self, entitlement_id: str) -> dict | None:
        found = [s for s in self.seats
                 if s["entitlement_id"] == entitlement_id and s["state"] in ("active", "retained")]
        return max(found, key=lambda s: s["id"]) if found else None

    def orders_of(self, uid: str) -> list[dict]:
        return [o for o in self.orders if o["user_id"] == uid]

    def credits_of(self, uid: str) -> list[dict]:
        return [c for c in self.credits if c["user_id"] == uid]

    def conversations_of(self, uid: str) -> list[dict]:
        return [c for c in self.conversations if c["owner_id"] == uid]


# ============================================================
# 对账
# ============================================================

def reconcile(source: pathlib.Path, target: pathlib.Path, at: int | None,
              old_root: pathlib.Path | None = None) -> int:
    report = Report()
    src = open_source(source)
    dst = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    dst.row_factory = sqlite3.Row

    # `REPO_ROOT` 是按「v2 在旧仓库里面」推出来的，跑到别的机器上（比如容器里
    # 只挂了 /v2）会解析成一个不存在的地方。所以要能显式指定。
    with V1Probe(old_root or REPO_ROOT, source) as probe:
        at = at if at is not None else _at_from_summary(target, src, probe)
        old = OldSide(src, probe, at)
        old.build_image()
        new = NewSide(dst, at)

        report.line("=" * 78)
        report.line("ChatShare v1 → v2 迁移对账")
        report.line("=" * 78)
        report.line(f"老库：{source}")
        report.line(f"新库：{target}")
        report.line(f"迁移时刻：{at}（{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(at))}）")
        report.line(f"老库用户 {len(old.auth)} / 新库用户 {len(new.users)}")
        report.line()

        _section_totals(report, old, new)
        _section_paid_users(report, old, new)
        _section_non_paid(report, old, new)
        _section_global(report, old, new)

    report.line()
    report.line("=" * 78)
    verdict = "通过" if report.failed == 0 else "不通过"
    report.line(f"结论：{verdict}（通过 {report.passed} 项，失败 {report.failed} 项）")
    if report.failures:
        report.line("失败明细（不含邮箱明文）：")
        for item in report.failures:
            report.line(f"  * {item}")
    report.line("=" * 78)

    print(report.text())
    return 0 if report.failed == 0 else 1


def _at_from_summary(target: pathlib.Path, src: sqlite3.Connection, probe: Any) -> int:
    """迁移时刻从摘要里读；没有就退回老库的最新业务时间。"""
    summary = target.with_suffix(target.suffix + ".migration-summary.json")
    if summary.exists():
        return int(json.loads(summary.read_text())["at"])
    from migrate_from_v1 import source_watermark

    return source_watermark(src)


def _section_totals(report: Report, old: OldSide, new: NewSide) -> None:
    report.line("一、总量")
    report.line(f"  老：user_auth {len(old.auth)}、orders {len(old.orders)}、"
                f"conversations {len(old.conversations)}、"
                f"accounts {len(old.accounts)}、payment_receipts {len(old.receipts)}")
    report.line(f"  新：users {len(new.users)}、orders {len(new.orders)}、"
                f"conversations {len(new.conversations)}、"
                f"accounts {len(new.accounts)}、"
                f"payment_receipts {len(new.receipts)}、"
                f"egress {len(rows(new.conn, 'SELECT * FROM egress'))}、"
                f"entitlements {len(new.entitlements)}、seats {len(new.seats)}、"
                f"compensations {len(new.compensations)}、"
                f"credit_entries {len(new.credits)}、"
                f"promo_codes {len(rows(new.conn, 'SELECT * FROM promo_codes'))}、"
                f"free_mounts {len(rows(new.conn, 'SELECT * FROM free_mounts'))}")
    report.line()


def _section_paid_users(report: Report, old: OldSide, new: NewSide) -> None:
    paid_ids = [uid for uid, image in old.images.items() if image["paid"]]
    report.line(f"二、付费用户逐人核对（{len(paid_ids)} 人）")
    if not paid_ids:
        report.line("  （无）")
        report.line()
        return

    for uid in sorted(paid_ids):
        image = old.images[uid]
        email = image["user"]["email"]
        tags = f"{image['tier']} {image['vehicle']} 人车"
        report.line(f"  -- 用户 {mask(email)} · {tags} --")

        ents = new.entitlements_of(uid)
        report.check(Check("权益份数（老库 1 份）", len(ents) == 1,
                           old=1, new=len(ents)))
        if not ents:
            report.line()
            continue
        ent = ents[0]

        # 1. 到期时间：迁移不重算，必须严格相等。
        report.check(Check("到期时间（老系统 tier_expiry 原值）",
                           int(ent["ends_at"]) == int(image["expiry"]),
                           old=image["expiry"], new=int(ent["ends_at"]),
                           detail="（不许重算，必须一字不差）"))
        # 2. 到期时间不早于迁移前 —— 底线条件，单独再列一次。
        report.check(Check("到期时间不早于迁移前", int(ent["ends_at"]) >= int(image["expiry"]),
                           old=f">= {image['expiry']}", new=int(ent["ends_at"]), comparable=False))
        # 3. 车型
        report.check(Check("车型", int(ent["vehicle"]) == int(image["vehicle"]),
                           old=image["vehicle"], new=int(ent["vehicle"])))
        # 4. 本属号 = 迁移时实际坐的号
        report.check(Check("本属号（迁移时坐的号）",
                           str(ent["home_account_id"]) == str(image["seat_account"]),
                           old=image["seat_account"], new=ent["home_account_id"]))
        # 5. 席位：一行 active，号与本属号一致
        seat = new.active_seat_of(ent["entitlement_id"])
        report.check(Check("当前席位（active，号 = 本属号）",
                           seat is not None and seat["state"] == "active"
                           and str(seat["account_id"]) == str(ent["home_account_id"]),
                           old=image["seat_account"],
                           new=None if seat is None else f"{seat['account_id']}:{seat['state']}",
                           comparable=False))
        # 6. 保留期：按老订单规则（7/30/90 → 1/3/6 天）
        retention_days = old.probe.retention_days(int(image["period_days"]))
        report.check(Check(f"保留期（老规则 {retention_days} 天）",
                           int(ent["retained_until"]) == int(ent["ends_at"]) + retention_days * 86400,
                           old=int(image["expiry"]) + retention_days * 86400,
                           new=int(ent["retained_until"])))
        # 7. 逐笔解释：replay 必须与 ends_at 一致
        from chatshare.commerce import entitlements as ent_mod

        replay = ent_mod.replay_on(new.conn, ent["entitlement_id"])
        report.check(Check("订单流水重算 = ends_at（可逐笔解释）",
                           int(replay.ends_at) == int(ent["ends_at"]),
                           old=int(ent["ends_at"]), new=int(replay.ends_at),
                           detail=f"步数 {len(replay.steps)}"))
        # 8. 订单笔数与金额
        old_orders = image["orders"]
        new_orders = new.orders_of(uid)
        report.check(Check("订单笔数", len(new_orders) == len(old_orders),
                           old=len(old_orders), new=len(new_orders)))
        report.check(Check("订单金额合计（分）",
                           sum(int(o["amount_minor"]) for o in new_orders)
                           == _old_amount_sum(old_orders),
                           old=_old_amount_sum(old_orders),
                           new=sum(int(o["amount_minor"]) for o in new_orders)))
        # 9. 支付凭证
        report.check(Check("支付凭证条数", image["receipts"] == sum(
            1 for o in new_orders if o["order_id"] in new.receipts),
            old=image["receipts"],
            new=sum(1 for o in new_orders if o["order_id"] in new.receipts)))
        # 10. 补时记录
        report.check(Check("补时记录条数（≥ 老库在该权益上的 compensate 条数）",
                           # 迁移会额外补一条「结转」记录来对齐 replay，所以是 ≥。
                           len([c for c in new.compensations
                                if c["entitlement_id"] == ent["entitlement_id"]])
                           >= _old_op_count(old, image["source_order_id"]),
                           old=_old_op_count(old, image["source_order_id"]),
                           new=len([c for c in new.compensations
                                    if c["entitlement_id"] == ent["entitlement_id"]]),
                           comparable=False))
        # 11. 对话
        old_conv = old.conversations_of(uid)
        new_conv = new.conversations_of(uid)
        old_broken = sum(1 for c in old_conv
                         if old.resolve_account(str(c.get("account") or "")) is None)
        new_broken = sum(1 for c in new_conv if c["mode"] == "unavailable")
        report.check(Check("对话条数", len(new_conv) == len(old_conv),
                           old=len(old_conv), new=len(new_conv)))
        report.check(Check("对不上号（标为不可用）的对话条数", new_broken == old_broken,
                           old=old_broken, new=new_broken))
        # 12. 付费用户不该拿迁移体验次数
        migrate_rows = [c for c in new.credits_of(uid) if c["source"] == credits.MIGRATE]
        report.check(Check("未领迁移补发的体验次数", not migrate_rows,
                           old=0, new=len(migrate_rows)))
        # 13. 上游号本身在新库里在册
        report.check(Check("原上游号在新库在册",
                           str(image["seat_account"]) in new.accounts,
                           old=image["seat_account"],
                           new=str(image["seat_account"]) in new.accounts, comparable=False))
        report.check(Check("原上游号有状态卡",
                           str(image["seat_account"]) in new.cards,
                           old=True, new=str(image["seat_account"]) in new.cards,
                           comparable=False))
        if image["generation"] > 1:
            report.line(f"    [note] 老库席位代次 = {image['generation']}（换过号）；"
                        "老库没存原号，本属号从迁移这一刻开始记。")
        report.line()


def _old_amount_sum(orders: list[dict]) -> int:
    from migrate_from_v1 import minor_of

    return sum(int(minor_of(o) or 0) for o in orders)


def _old_op_count(old: OldSide, order_id: str) -> int:
    count = 0
    for op in old.ops:
        if str(op.get("order_id") or "") != order_id:
            continue
        try:
            payload = json.loads(op.get("payload") or "{}")
        except ValueError:
            continue
        if payload.get("action") == "compensate" and int(payload.get("extra_seconds") or 0):
            count += 1
    return count


def _section_non_paid(report: Report, old: OldSide, new: NewSide) -> None:
    """Q88：非付费用户每人 10 次体验（7 天），没有人被当错身份。"""
    report.line("三、非付费用户（Q88 统一进入新规则）")
    non_paid = [uid for uid, image in old.images.items() if not image["paid"]]
    missing_user = [uid for uid in non_paid if uid not in new.users]
    no_credit = []
    wrong_amount = []
    wrong_expiry = []
    wrongly_paid = []
    for uid in non_paid:
        grant = [c for c in new.credits_of(uid)
                 if c["source"] == credits.MIGRATE and c["ref"] == MIGRATE_TAG]
        if not grant:
            no_credit.append(mask(old.images[uid]["user"]["email"]))
            continue
        row = grant[0]
        if int(row["amount"]) != config.settings.trial_credits:
            wrong_amount.append(mask(old.images[uid]["user"]["email"]))
        if int(row["expires_at"]) != new.at + config.settings.trial_credit_days * 86400:
            wrong_expiry.append(mask(old.images[uid]["user"]["email"]))
        if new.entitlements_of(uid):
            wrongly_paid.append(mask(old.images[uid]["user"]["email"]))

    report.check(Check("非付费用户都在新库里", not missing_user,
                       old=len(non_paid), new=len(non_paid) - len(missing_user),
                       detail=f"缺 {missing_user}"))
    report.check(Check(f"每人 {config.settings.trial_credits} 次迁移补发",
                       not no_credit, old=len(non_paid),
                       new=len(non_paid) - len(no_credit), detail=f"缺 {no_credit}"))
    report.check(Check("补发次数 = 10", not wrong_amount,
                       old=config.settings.trial_credits, new=config.settings.trial_credits,
                       detail=f"异常 {wrong_amount}"))
    report.check(Check(f"有效期 = {config.settings.trial_credit_days} 天",
                       not wrong_expiry,
                       old=new.at + config.settings.trial_credit_days * 86400,
                       new=new.at + config.settings.trial_credit_days * 86400,
                       detail=f"异常 {wrong_expiry}"))
    report.check(Check("非付费用户没有被当成付费用户（无生效权益）", not wrongly_paid,
                       old=0, new=len(wrongly_paid), detail=f"{wrongly_paid}"))

    # 反向：新库里有效益的用户应当正好是那批付费用户。
    paid_ids = {uid for uid, image in old.images.items() if image["paid"]}
    holders = {e["user_id"] for e in new.entitlements}
    report.check(Check("持有权益的用户 = 老库判定的付费用户", holders == paid_ids,
                       old=len(paid_ids), new=len(holders),
                       detail=f"多出 {[mask('') + u[:8] for u in holders - paid_ids]}"))
    report.line(f"  非付费用户 {len(non_paid)} 人；老规则的试用/签到/邀请记录一律不搬（Q88）")
    report.line()


def _section_global(report: Report, old: OldSide, new: NewSide) -> None:
    report.line("四、全库一致性")

    pending = [o for o in new.orders if o["status"] == "pending"]
    report.check(Check("「已付款、等待分配」/ 待支付订单数为 0", len(pending) == 0,
                       old=0, new=len(pending), detail=f"{[o['order_id'] for o in pending][:5]}"))

    paid_no_ent = [o for o in new.orders
                   if o["status"] == "paid" and o["order_id"] in new.receipts
                   and not o["entitlement_id"]]
    report.check(Check("有支付凭证的订单都挂到了月票上", len(paid_no_ent) == 0,
                       old=0, new=len(paid_no_ent),
                       detail=f"{[o['order_id'] for o in paid_no_ent][:5]}"))

    money_old = _old_amount_sum(old.orders)
    money_new = sum(int(o["amount_minor"]) for o in new.orders)
    report.check(Check("订单金额总额（分）", money_old == money_new,
                       old=money_old, new=money_new))

    receipt_money_old = sum(int(r["amount_minor"] or 0) for r in
                            read_optional(old.conn, "payment_receipts"))
    receipt_money_new = sum(int(r["amount_minor"]) for r in new.receipts.values())
    report.check(Check("支付凭证金额总额（分）", receipt_money_old == receipt_money_new,
                       old=receipt_money_old, new=receipt_money_new))

    resolved = {u for u in new.users}
    dangling = [c["conv_id"] for c in new.conversations if c["owner_id"] not in resolved]
    report.check(Check("对话归属都能落到新库的用户上", not dangling,
                       old=0, new=len(dangling), detail=f"{dangling[:5]}"))

    bad_mode = [c["conv_id"] for c in new.conversations
                if c["mode"] == "unavailable" and c["account_id"]]
    report.check(Check("unavailable 的对话不指向任何号", not bad_mode,
                       old=0, new=len(bad_mode), detail=f"{bad_mode[:5]}"))

    listed = {o.offer_id for o in offers.catalog()}
    bad_offer = [o["order_id"] for o in new.orders if o["offer_id"] not in listed]
    report.check(Check("订单都挂在在售商品上", not bad_offer,
                       old=0, new=len(bad_offer), detail=f"{bad_offer[:5]}"))

    cred_total = sum(int(c["amount"]) for c in new.credits)
    expected = (len([u for u, i in old.images.items() if not i["paid"]])
                * config.settings.trial_credits)
    report.check(Check("体验次数总额 = 非付费用户数 × 10", cred_total == expected,
                       old=expected, new=cred_total))

    report.line()


# ============================================================
# CLI
# ============================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="v1 → v2 迁移对账")
    parser.add_argument("--source", type=pathlib.Path, required=True)
    parser.add_argument("--target", type=pathlib.Path, required=True)
    parser.add_argument("--at", type=int, default=None,
                        help="迁移时刻；默认从 <target>.migration-summary.json 读")
    parser.add_argument("--old-root", type=pathlib.Path, default=None,
                        help=f"旧系统源码根目录；默认 {REPO_ROOT}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return reconcile(args.source, args.target, args.at, args.old_root)


if __name__ == "__main__":
    raise SystemExit(main())
