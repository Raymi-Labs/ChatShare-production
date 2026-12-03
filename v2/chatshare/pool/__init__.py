"""号池：上游账号、出口、分配、健康三态、换号与换回、释放清理。

依赖只能往下走：``pool`` 可以引用 ``upstream``（闸口），不能反过来。
模块分工见各文件开头；两处注入接口是给 ``upstream/client.py`` 实现的：

* :class:`chatshare.pool.health.UpstreamChecks` —— 完整检查与探活
* :class:`chatshare.pool.release.AccountCleaner` —— 释放时的清除与读回验证
"""
from chatshare.pool import accounts, allocate, egress, health, release, swap  # noqa: F401

__all__ = ["accounts", "allocate", "egress", "health", "release", "swap"]
