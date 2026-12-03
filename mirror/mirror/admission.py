"""同一个号上同一个席位，同时最多几条生成在飞。

## 规格从哪来

设计文档 `docs/design-v2/01-architecture.md` §90（PRD Q55）写的是：

    每个用户在同一个号上最多同时 2 条生成；**整个号的总并发不设上限**，
    只记录，供判断繁忙。

这句话里两个「上限」很容易读反。**限的是「同一个席位」，不是「同一个号」**：
一辆车上三个人各自开两个标签页同时发，是三条生成、三个席位，都合法；
而上限是给**一个人**的——一个人开十个标签页，不该变成十份并行压力压在同
一个共享账号上。号的总并发「不设上限、只记录」是 2026-09 定下的（beta83 取消的
就是那个全局闸），所以这里**不设**那个。

## 为什么是内存里的

和 `limits.py` 同一个理由：一个容器一个进程，放库里意味着每条发送前多一次
写事务，而被限流的时候那条路正是要快的那条。重启清零可以接受——它防的是
一个人开一堆标签页，不是精确记账。

## 为什么释放挂在**流**上

发送的响应是 SSE 流。「生成还在跑」这段时间是**流的生命周期**，不是
「响应头返回之前」——响应头几毫秒就回来了，而生成要几十秒。按后者算的话，
第三、第四发会在第二发还在生成时全部放行，这个闸等于没有。
"""

from __future__ import annotations

from .lifetime import current


class Permit:
    def __init__(self, sends, key):
        self.sends, self.key, self.active = sends, key, True

    def release(self):
        if self.active:
            self.active = False
            self.sends.release(self.key)

# 每个 (号, 席位) 同时最多几条生成。见模块文档：这是 PRD Q55 的数。
MAX_PER_SEAT = 2


class Sends:
    """在飞的生成数，按 `(号, 席位)` 记。"""

    def __init__(self, limit: int = MAX_PER_SEAT) -> None:
        self.limit = limit
        self._live: dict[str, int] = {}

    def acquire(self, key: str) -> bool:
        """要一个名额。满了返回 False（调用方据此拒绝这一次发送）。"""
        now = self._live.get(key, 0)
        if now >= self.limit:
            return False
        self._live[key] = now + 1
        return True

    def release(self, key: str) -> None:
        """还一个名额。**可以被调用多次**——重复归还到 0 就键删掉，不让它变成负数。

        幂等是必需的：释放挂在流的 `finally` 上，而流可能因为客户端断开、
        上游出错、或者我们自己的收尾逻辑被走两遍。
        """
        if isinstance(key, Permit):
            key.release()
            return
        now = self._live.get(key, 0)
        if now <= 1:
            self._live.pop(key, None)
        else:
            self._live[key] = now - 1

    def in_flight(self, key: str) -> int:
        return self._live.get(key, 0)

    def take(self, key: str) -> Permit | None:
        if not self.acquire(key):
            return None
        permit = Permit(self, key)
        owner = current.get()
        if owner is not None:
            owner.releases.append(permit.release)
        return permit
