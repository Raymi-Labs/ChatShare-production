"""导入一个号：**没有 UA 的凭据不是凭据**。

这条规矩是量出来的，不是写出来的：只给会话令牌、UA 留空（2026-10-16 真有这么一批
凭据进来），镜像会把模板里那个真 Chrome UA 顶上去，所以**乘客那一路是好的**；
而体检工具不知道模板，只能发一个裸 `Mozilla/5.0`，上游把它当机器人、回一个 8 KB
的匿名页——于是同一个号**镜像说能用、体检说死了**。两个仪表结论相反，运营就没法
判断，而代价是本该在卖的车被当死的、或者反过来。所以这里当场拒。
"""
from __future__ import annotations

import json

import pytest

from carpool import import_account


def _run(record: dict) -> None:
    import_account.put_record(None, record, tier="plus", purpose="paid")


def test_没有_user_agent_就拒() -> None:
    record = {"account_id": "acc-1", "session_token_v2": "sess-abc|||def",
              "access_token": "t"}
    with pytest.raises(import_account.CredentialRejected) as caught:
        _run(record)
    assert "user_agent" in str(caught.value)


def test_带_user_agent_才往下走(tmp_path) -> None:
    """（走到库那一步就会因为 conn=None 报别的错——这里只确认 UA 那一道放行了。）"""
    record = {"account_id": "acc-1", "session_token_v2": "sess-abc|||def",
              "access_token": "t",
              "user_agent": "Mozilla/5.0 (Macintosh) Chrome/151.0.0.0 Safari/537.36"}
    with pytest.raises(Exception) as caught:
        _run(record)
    assert "user_agent" not in str(caught.value)
