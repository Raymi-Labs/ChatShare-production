"""席位标识与跨库撞号检测（Phase 2 · 任务 2.4）。

## 为什么需要这一层

两个库各自用 `pb-<owner_id>` 表示席位，而 `owner_id` 是**各库自己的自增主键**
（`mirror_control/migrations/0001_mirror_core.sql:241`、
`carpool/migrations/0020_public_benefit.sql:3`）。同一个数字在两个库里指向
**不同的人**，所以 `pb-12` 在商业侧和公益侧可能同时存在、且是两个不同的用户。

而席位字符串是**授权的一部分**：pass 把它签进凭据，`tab_binding` 用它派生绑定，
`seats.py:393-412` 用它做账本作用域。两个站合并后若仍用同一个字符串表示两个
不同的人，任何一处"按席位查"都会查到别人的数据——这是 I2 的直接破口。

## 为什么不能"懒迁移"

`pb-<id>` 这个旧形式本身**不可判定归属**：只看到 `pb-12`，无法知道它来自哪个库。
因此不能"读到旧 ID 时再判断"，必须在切换前把每一行的站点固定下来，形成不可变
映射表；这也是为什么本模块把 `legacy` 与 `prefixed` 明确分成两种类型，而不是
用一个正则把两者都当成"席位"。
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

Site = Literal["commercial", "public"]

#: 旧形式。两个库都用它，因此它**不携带归属**。
LEGACY_PATTERN = re.compile(r"^pb-(?P<owner>[0-9]+)$")
#: 新形式。站点前缀把归属写进字符串本身。
PREFIX = {"commercial": "c", "public": "p"}
PREFIXED_PATTERN = re.compile(r"^(?P<site>[cp])-(?P<owner>[0-9]+)$")
#: 旧绑定形式。与旧席位一样不带归属，必须同样迁移。
LEGACY_BINDING_PATTERN = re.compile(r"^b-(?P<owner>[0-9]+)$")


@dataclass(frozen=True)
class Seat:
    """一个已经确定归属的席位。"""

    site: Site
    owner_id: int

    @property
    def raw(self) -> str:
        return f"{PREFIX[self.site]}-{self.owner_id}"

    @property
    def binding(self) -> str:
        # 绑定 id 是席位 id 前面加一个 `b`：`bc-12` / `bp-12`。
        # 与旧绑定 `b-<owner>` 相比多了一个站点字母，因此两者不会互相匹配；
        # 这是刻意的——旧绑定解析不出归属，混用会让绑定校验悄悄通过。
        return f"b{PREFIX[self.site]}-{self.owner_id}"


@dataclass(frozen=True)
class LegacySeat:
    """旧形式：能解析出数字，但**解析不出归属**。

    保留这个类型而不是直接返回 `Seat`，是为了让调用方无法在缺省站点的情况下
    蒙混过关——要拿到 `Seat`，必须显式声明这个 ID 来自哪个库。
    """

    owner_id: int

    def owned_by(self, site: Site) -> Seat:
        return Seat(site=site, owner_id=self.owner_id)


class InvalidSeat(ValueError):
    """既不是旧形式也不是新形式的字符串。"""


def parse(raw: str) -> Seat | LegacySeat:
    """解析一个席位字符串。

    返回值有两种，调用方必须分别处理：`Seat` 自带归属，`LegacySeat` 需要调用方
    声明来源库。未知形状抛错，**不返回 None**——静默的 None 会退化成"无归属"，
    而"无归属"在授权判断里通常等于放行。
    """
    if not isinstance(raw, str):
        raise InvalidSeat(f"seat id must be str, got {type(raw).__name__}")
    prefixed = PREFIXED_PATTERN.match(raw)
    if prefixed:
        site = "commercial" if prefixed.group("site") == "c" else "public"
        return Seat(site=site, owner_id=int(prefixed.group("owner")))
    legacy = LEGACY_PATTERN.match(raw)
    if legacy:
        return LegacySeat(owner_id=int(legacy.group("owner")))
    raise InvalidSeat(f"unrecognised seat id: {raw!r}")


def format_seat(site: Site, owner_id: int) -> str:
    """按站点格式化席位 id。`site` 不在白名单时抛错而不是拼一个近似值。"""
    if site not in PREFIX:
        raise InvalidSeat(f"unknown site: {site!r}")
    if not isinstance(owner_id, int) or owner_id < 0:
        raise InvalidSeat(f"owner_id must be a non-negative int, got {owner_id!r}")
    return Seat(site=site, owner_id=owner_id).raw


@dataclass(frozen=True)
class Collision:
    """两个库中同一个数字的席位。合并后它们会指向同一个字符串。"""

    owner_id: int

    @property
    def legacy(self) -> str:
        return f"pb-{self.owner_id}"

    def commercial(self) -> str:
        return Seat(site="commercial", owner_id=self.owner_id).raw

    def public(self) -> str:
        return Seat(site="public", owner_id=self.owner_id).raw


def collisions(commercial_ids: Iterable[int], public_ids: Iterable[int]) -> list[Collision]:
    """返回两个库中**同时存在**的 owner_id。

    这些数字是迁移的硬约束：切换前必须为它们建立映射，且映射一旦生成不可变
    （两个库的自增会继续增长，迟到的映射会把新行也卷进来）。
    """
    left = {int(value) for value in commercial_ids}
    right = {int(value) for value in public_ids}
    return [Collision(owner_id=value) for value in sorted(left & right)]
