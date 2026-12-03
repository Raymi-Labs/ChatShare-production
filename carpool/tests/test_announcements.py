"""公告：谁看得到哪一条，以及「读过」是什么意思。

规则只有四条，但每一条都有一种**泄漏**的形态：草稿漏到用户面前、
撤下来的还在、同一条弹两次、一次弹两条。所以这一份测的是边界，
不是排版。
"""
from __future__ import annotations

import pytest

from carpool import announcements, clock
from tests.conftest import make_user


@pytest.fixture(autouse=True)
def _neat(db):
    """一个干净的环境：这一份测试不涉及号池，但建库的夹具是共用的。"""


def _put(db, aid, *, title="标题", body="正文", state=announcements.PUBLISHED,
         pinned=False, banner=False, at=None):
    return db.write_now(lambda c: announcements.write_on(
        c, aid, title, body, pinned=pinned, banner=banner, state=state, at=at))


def test_草稿和撤下来的都看不到(db, at):
    """这是整份文件里最重要的一条：**后台在写的东西不能漏出去**。"""
    _put(db, "a1", title="草稿", state=announcements.DRAFT, at=at)
    _put(db, "a2", title="撤下来的", state=announcements.WITHDRAWN, at=at)
    _put(db, "a3", title="正常的", at=at)
    rows = db.read_now(lambda c: announcements.published_on(c))
    assert [row["announcement_id"] for row in rows] == ["a3"]


def test_置顶排在最前面_其余按发布时间倒序(db, at):
    _put(db, "a1", title="早", at=at)
    _put(db, "a2", title="晚", at=at + 100)
    _put(db, "a3", title="置顶", pinned=True, at=at - 500)
    rows = db.read_now(lambda c: announcements.published_on(c))
    assert [row["announcement_id"] for row in rows] == ["a3", "a2", "a1"]


def test_横幅只给没读过的人(db, at):
    user = make_user(db)
    _put(db, "a1", banner=True, at=at)

    assert db.read_now(
        lambda c: announcements.banner_for_on(c, user))["announcement_id"] == "a1"
    db.write_now(lambda c: announcements.mark_read_on(c, user, "a1", at))
    assert db.read_now(lambda c: announcements.banner_for_on(c, user)) is None


def test_读过之后它还在公告板上(db, at):
    """「读过了」只是不再弹横幅。

    让它从公告板上消失的话，用户点掉横幅之后就再也找不到它了——
    而横幅上只有第一段。
    """
    user = make_user(db)
    _put(db, "a1", banner=True, at=at)
    db.write_now(lambda c: announcements.mark_read_on(c, user, "a1", at))
    assert len(db.read_now(lambda c: announcements.published_on(c))) == 1


def test_不弹的公告不进横幅(db, at):
    """只置顶不弹是一种正常用法（例如更新了价目表）。"""
    user = make_user(db)
    _put(db, "a1", pinned=True, at=at)
    assert db.read_now(lambda c: announcements.banner_for_on(c, user)) is None


def test_一次只弹一条_读掉才轮到下一条(db, at):
    """两条未读的横幅同时出现，用户会当成一个要读完的列表然后不看。"""
    user = make_user(db)
    _put(db, "a1", banner=True, at=at)
    _put(db, "a2", banner=True, at=at + 100)

    first = db.read_now(lambda c: announcements.banner_for_on(c, user))
    assert first["announcement_id"] == "a2", "应该先弹最新的那条"
    db.write_now(lambda c: announcements.mark_read_on(c, user, "a2", at))
    second = db.read_now(lambda c: announcements.banner_for_on(c, user))
    assert second["announcement_id"] == "a1"


def test_重复标记已读不出错(db, at):
    """双击、开两个标签，都会走到这里。第二次不该报错。"""
    user = make_user(db)
    _put(db, "a1", banner=True, at=at)
    db.write_now(lambda c: announcements.mark_read_on(c, user, "a1", at))
    db.write_now(lambda c: announcements.mark_read_on(c, user, "a1", at + 10))
    rows = db.read_now(lambda c: c.execute(
        "SELECT read_at FROM announcement_reads WHERE announcement_id='a1'"
    ).fetchall())
    assert len(rows) == 1
    # 第一次看到它才是那个时刻，第二次不覆盖。
    assert rows[0]["read_at"] == at


def test_一个人的已读不影响另一个人(db, at):
    one = make_user(db, "one@example.com")
    two = make_user(db, "two@example.com")
    _put(db, "a1", banner=True, at=at)
    db.write_now(lambda c: announcements.mark_read_on(c, one, "a1", at))
    assert db.read_now(lambda c: announcements.banner_for_on(c, two)) is not None


def test_重新发布不把它顶到最前面(db, at):
    """先草稿后发布是常规路径，改一条已发布的不该让它变成「新的」。"""
    _put(db, "a1", title="旧", at=at)
    _put(db, "a2", title="新", at=at + 100)
    _put(db, "a1", title="旧（改了一个字）", at=at + 200)
    rows = db.read_now(lambda c: announcements.published_on(c))
    assert [row["announcement_id"] for row in rows] == ["a2", "a1"]
    assert rows[1]["title"] == "旧（改了一个字）"


def test_没有公告时公告板是空的而不是报错(db, at):
    rows = db.read_now(lambda c: announcements.published_on(c))
    assert rows == []
