"""频率限制：同一件事，同一个来源，短时间内不要做太多次。

## 为什么放在内存里

一个容器、一个进程。放库里意味着每次尝试都要一次写事务，而写是串行的——
被刷的时候，限制器本身会成为那条被堵住的路。代价是重启之后计数清零。
可以接受：它防的是脚本化的连打和撞库，不是精确记账。

**所以它只在单进程下是对的。** 哪天真要开多个 worker，这一条要先搬到
Redis 或者库里，否则每个 worker 各限各的，实际额度是「配置值 × worker 数」。
这句话写在这里，是因为那种错误在扩缩容的那一天才会暴露，而那时候没人记得
这个文件。

## 按什么键

按「动作 + 来源摘要」。来源是 IP 的摘要（`web.client_of` 那一套）——
限制器不需要知道谁，只需要知道「是不是同一个来源」。

**绝不做全局计数**：一个人刷得再凶，也不该让其他人登不进来。

登录额外按邮箱再限一道（`login-email`）：撞库的人会换 IP，但目标邮箱不换。

## 窗口是滑动的

`(次数, 秒数)` 的意思是「最近 N 秒内最多 M 次」。用固定窗口
（「每分钟清零」）有一个众所周知的毛病：第 59 秒打满 M 次、第 61 秒再打满
M 次，两秒之内就是 2M 次。

## 成功了要清账

`forget` 在动作成功之后调用。不调的话，「试了两次密码想起来了」的正常用户
会带着那两次失败继续过日子，第三次手滑就被挡在门外——而被挡住的那些人里，
绝大多数是真人。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from . import clock

# 动作 → (多少次, 多少秒)。
#
# 注册和找回密码故意卡得很紧（一小时 5 次 / 3 次）：这两件事都会**发信**，
# 而信是从我们的域名出去的。被拿来刷的话，受损的是发信域名的信誉，
# 那是要花几个月才能修回来的东西。
RULES: dict[str, tuple[int, int]] = {
    "register": (5, clock.HOUR),
    "login": (10, 5 * clock.MINUTE),
    "login-email": (20, clock.HOUR),
    # 后台登录：入口只有几个人用，额度给得比乘客紧。两条键的理由和
    # 乘客登录一样——`admin-login` 按 IP 挡脚本，`admin-login-user`
    # 按 (IP, 用户名) 挡撞库，又不会让攻击者用一个陌生 IP 把真管理员锁在外面。
    "admin-login": (10, 5 * clock.MINUTE),
    "admin-login-user": (20, clock.HOUR),
    "forgot": (3, clock.HOUR),
    "resend": (3, clock.HOUR),
    "order": (20, clock.HOUR),
    "enter": (60, clock.HOUR),
    "feedback-attempt": (30, clock.HOUR),
    "feedback-source": (120, clock.HOUR),
}

# 表最多记多少个键。每个键是一条 IP/邮箱，攻击者可以造出无数个。
# 满了就**淘汰最久没动过的十分之一**，而不是清空整张表——
# 清空等于给攻击者一个「把限制器重置」的动作。
MAX_KEYS = 20_000

# 一个键最多留几倍于额度的尝试记录。见 `check` 里那段。
PER_KEY_CAP = 4


@dataclass(frozen=True)
class Verdict:
    ok: bool
    # 还要等几秒。被拒的时候给用户看「请过几分钟再试」比「操作太频繁」有用。
    retry_after: int = 0


class Limiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[int]] = {}

    def _prune(self, key: str, at: int, seconds: int) -> deque[int]:
        hits = self._hits.setdefault(key, deque())
        edge = at - seconds
        while hits and hits[0] <= edge:
            hits.popleft()
        return hits

    def _evict(self) -> None:
        """表满了，丢掉最久没动过的那十分之一。"""
        if len(self._hits) <= MAX_KEYS:
            return
        order = sorted(self._hits,
                       key=lambda k: self._hits[k][-1] if self._hits[k] else 0)
        for key in order[:max(1, MAX_KEYS // 10)]:
            del self._hits[key]

    def check(self, action: str, key: str, at: int | None = None) -> Verdict:
        """记一次尝试，并回答「准不准」。

        **被拒的尝试也记账。** 不记的话，一个被挡住的脚本可以一直打下去：
        每次都被拒，但每次都不计入，于是窗口里永远是空的——而它只要一直打，
        撞上正确答案的那一次就进来了。记了的话，连续猛打的状态是「一直拒」，
        而不是「每个窗口放 10 次」。

        账本有上限（`PER_KEY_CAP` 倍额度）：连续猛打时队尾不再变长，
        因为内存也要有上限，而**判定不会因此改变**——它已经在上限之上了。
        """
        times, seconds = RULES[action]
        at = clock.now() if at is None else at
        full = f"{action}:{key}"
        hits = self._prune(full, at, seconds)
        if len(hits) >= times:
            if len(hits) < times * PER_KEY_CAP:
                hits.append(at)
            return Verdict(ok=False, retry_after=max(1, hits[0] + seconds - at))
        hits.append(at)
        self._evict()
        return Verdict(ok=True)

    def forget(self, action: str, key: str) -> None:
        """成功之后清账。见模块文档。"""
        self._hits.pop(f"{action}:{key}", None)


# 进程内唯一的一份。路由直接用它。
limiter = Limiter()
