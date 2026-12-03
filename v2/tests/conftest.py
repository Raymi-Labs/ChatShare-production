"""测试夹具。

规则层不需要上游：所有测试在临时目录里建一个真实 SQLite 库，
时间用 clock.frozen 钉住。
"""
import os
import pathlib
import sys

import pytest

# 环境变量必须在导入 chatshare 之前设好——config.settings 是导入时求值的。
# 这些值要和生产的形状一致（方案 6.3：主站和聊天域是两台机器）。
os.environ.setdefault("SITE_ORIGIN", "https://chatshare.tv")
os.environ.setdefault("CHAT_PLUS_ORIGIN", "https://plus.chatshare.tv")
os.environ.setdefault("CHAT_PRO_ORIGIN", "https://pro.chatshare.tv")
os.environ.setdefault("CHAT_FREE_ORIGIN", "https://free.chatshare.tv")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from chatshare import clock  # noqa: E402
from chatshare.db import Db  # noqa: E402

FIXED_NOW = 1_790_000_000


@pytest.fixture
def frozen_time():
    with clock.frozen(FIXED_NOW):
        yield FIXED_NOW


@pytest.fixture
def db(tmp_path, frozen_time):
    database = Db(tmp_path / "test.db")
    database.migrate()
    yield database
    database.close_all()


@pytest.fixture
def seed(db):
    """建一个能用的上游号 + 出口。返回 account_id。"""
    def _seed(account_id="a_test0000000000000001", *, plan="plus", status="normal",
              egress="g_test0000000000001", url="http://127.0.0.1:1080"):
        with db.write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO egress(egress_id, url, label) VALUES (?,?,?)",
                (egress, url, "测试出口"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO accounts(account_id, plan_type, status, egress_id, fingerprint, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (account_id, plan, "normal", egress, '{"user-agent":"test"}', FIXED_NOW),
            )
            conn.execute(
                "INSERT OR REPLACE INTO state_cards(account_id, status, reason, cooldown_until, since, downgrade_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (account_id, status, "", 0, FIXED_NOW, 0, FIXED_NOW),
            )
        return account_id
    return _seed
