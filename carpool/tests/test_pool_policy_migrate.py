"""D2: pool_policy legacy→public_shared，席位历史隔离验收。

三个场景：
1. 公益号 _eligible_on 返回的行包含 pool_policy='public_shared'
2. for_account('plus', 'public_shared', site_type='public') 返回 public_history=False（隔离）
3. for_account('plus', 'legacy', site_type='public') 返回 public_history=True（老号兼容）
"""
import sys
import os

# mirror 不在 carpool venv 的 site-packages 里；按实际仓库布局插入路径。
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if os.path.join(_REPO_ROOT, 'mirror') not in sys.path:
    sys.path.insert(0, os.path.join(_REPO_ROOT, 'mirror'))

from mirror.policy import for_account  # noqa: E402
from carpool import clock  # noqa: E402
from carpool import public_benefit as pb  # noqa: E402
from tests.conftest import add_public_account  # noqa: E402


def test_eligible_on_rows_carry_public_shared(db, at):
    """_eligible_on 返回的每一行都带 pool_policy='public_shared'。"""
    with clock.frozen(at):
        add_public_account(db, 'acc-pol', tier='plus', at=at)
        rows = db.read_now(lambda c: pb._eligible_on(c, at))
    assert any(r['account_id'] == 'acc-pol' for r in rows), "账号未出现在候选列表中"
    for r in rows:
        assert r['pool_policy'] == 'public_shared', (
            f"账号 {r['account_id']} 的 pool_policy={r['pool_policy']!r}，期望 'public_shared'"
        )


def test_for_account_public_shared_isolates_history():
    """public_shared 策略下席位历史不共享（隔离模式）。"""
    p = for_account('plus', 'public_shared', site_type='public')
    assert p.public_history is False, (
        f"public_shared 应为隔离（False），实际 public_history={p.public_history}"
    )


def test_for_account_legacy_shares_history():
    """legacy 策略保持历史共享，兼容老公益号。"""
    p = for_account('plus', 'legacy', site_type='public')
    assert p.public_history is True, (
        f"legacy 应为共享（True），实际 public_history={p.public_history}"
    )
