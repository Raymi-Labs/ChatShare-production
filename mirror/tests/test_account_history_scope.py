"""历史可见性跟着号走，不跟着站走（账本合并 · M1）。

合并号池之后，公益会借到商业的号。商业号上有付费用户的对话；公益镜像如果
仍按站点级开关把历史全开，免费用户就能翻到别人的付费内容。这一组测试锁住
三件事：

1. 公益号（legacy / public_shared）仍然共享历史——否则上线瞬间侧边栏变空；
2. 商业池（shared_5 / shared_3）不共享；
3. 独享号（exclusive）虽然主人能看全量，但对"公益共享"仍然是 False。
"""
from __future__ import annotations

import pytest

from mirror.policy import for_account


@pytest.mark.parametrize("policy", ["legacy", "public_shared"])
def test_public_accounts_still_share_history(policy):
    """默认 True 不能改：现有公益号不带策略字段，按 legacy 处理。"""
    assert for_account("plus", policy).public_history is True


@pytest.mark.parametrize("policy", ["shared_5", "shared_3"])
def test_commercial_pools_do_not_share_history(policy):
    """付费乘客的对话不能出现在公益站。"""
    assert for_account("plus", policy).public_history is False


def test_exclusive_owner_scope_is_not_public_sharing():
    """`account_wide`（主人看全量）和 `public_history`（乘客共享）是两件事。"""
    policy = for_account("plus", "exclusive")
    assert policy.account_wide is True
    assert policy.public_history is False


def test_unknown_policy_is_still_rejected():
    with pytest.raises(ValueError, match="pool policy"):
        for_account("plus", "shared_7")
