"""成批导入采下来的号：一份凭据数组 → 池子里的号。

这条路存在的理由是运营手上的凭据**成批**来（浏览器一次导出十几个）。一个一个
手工 pipe 意味着十几处手工，而十几处手工里必然有一次漏掉——漏掉的后果是那个号
留在停用状态，而没人知道为什么货架上少一个号。
"""
from __future__ import annotations

from carpool.db import Db
from carpool.offers import sync_on

from carpool import accounts, import_sessions


def _db(tmp_path) -> Db:
    db = Db(tmp_path / "t.db")
    db.migrate()
    db.write_now(sync_on)
    return db


def _record(account_id="acc-1", tier="plus", token="sess-x"):
    return {"account_id": account_id, "tier": tier, "session_token_v2": token,
            "access_token": "a", "jar": {}, "user_agent": "ua",
            "originator": "chatgpt.com"}


def test_一批号一次进池(tmp_path):
    """旧批量入口已停用：一批号照常逐条报出，但**一条都不写库**。"""
    db = _db(tmp_path)
    counts = import_sessions.import_all(
        db, [_record("acc-1"), _record("acc-2", tier="free")], log=lambda *_: None)
    assert counts == {"imported": 0, "skipped": 2}
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM accounts").fetchone()[0]) == 0
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM account_credentials").fetchone()[0]) == 0
    db.close()


def test_导入即启用已不再存在(tmp_path):
    """重新采一份凭据不会自动解除运营暂停，旧入口也不再写任何东西。

    这条曾经断言「导入即启用」；入口停用后那个语义随它一起退场，而
    「暂停保持暂停」现在由验证向导的 CAS 提交保证（test_final_imports.py）。
    """
    db = _db(tmp_path)
    db.write_now(lambda c: accounts.add_on(c, "acc-1", "plus"))
    db.write_now(lambda c: c.execute(
        "UPDATE accounts SET status='paused' WHERE account_id='acc-1'"))
    import_sessions.import_all(db, [_record("acc-1")], log=lambda *_: None)
    assert db.read_now(lambda c: c.execute(
        "SELECT status FROM accounts WHERE account_id='acc-1'").fetchone()[0]) == "paused"
    db.close()


def test_没有会话令牌的记录跳过并报出(tmp_path):
    """一份没有会话令牌的「凭据」导进去，只会让那个号看起来是配好的——
    而它照样进不去（实测：页面渲染不出乘客的账号）。"""
    db = _db(tmp_path)
    counts = import_sessions.import_all(
        db, [_record("acc-1", token=""), {"account_id": "", "session_token_v2": "x"}],
        log=lambda *_: None)
    assert counts == {"imported": 0, "skipped": 2}
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]) == 0
    db.close()


def test_认不出的档位按_plus(tmp_path):
    """档位归一化还在（记录仍被解析），但入口停用后它不再写库。"""
    db = _db(tmp_path)
    counts = import_sessions.import_all(
        db, [_record("acc-1", tier="weird")], log=lambda *_: None)
    assert counts == {"imported": 0, "skipped": 1}
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM accounts").fetchone()[0]) == 0
    db.close()


def test_全部拒绝时非零退出_并指向导入向导(tmp_path, monkeypatch, capsys):
    """「导入 0 个」不是成功。退出码要非零，提示要指向 /console/imports，
    并且不能再出现「5 分钟内开始使用」这种让人以为已经在跑的文案。"""
    import io
    import json
    from dataclasses import replace

    monkeypatch.setattr(import_sessions, "settings",
                        replace(import_sessions.settings,
                                db_path=str(tmp_path / "cli.db")))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([_record("acc-1")])))

    assert import_sessions.main([]) != 0

    out = capsys.readouterr()
    assert "/console/imports" in out.err
    assert "5 分钟" not in out.out and "5 分钟" not in out.err
    assert "没有任何号被写入" in out.err
