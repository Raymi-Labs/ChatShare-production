"""频率限制。

这一份测的是**计数本身**：窗口怎么滑、键怎么分、被拒的尝试算不算数。
它不经过 HTTP——路由那一层只多一句「超了就跳回原页面」，那是 `test_web`
的事。
"""
from __future__ import annotations

from mirror_control import clock, limits


def test_没到上限就放行():
    limiter = limits.Limiter()
    times, _ = limits.RULES["login"]
    for i in range(times):
        assert limiter.check("login", "ip-1", at=1000 + i).ok, f"第 {i+1} 次被拒"


def test_到上限就拒():
    limiter = limits.Limiter()
    times, _ = limits.RULES["login"]
    for i in range(times):
        limiter.check("login", "ip-1", at=1000 + i)
    assert not limiter.check("login", "ip-1", at=1000 + times).ok


def test_窗口滑动_过了窗口就放行():
    """固定窗口的毛病在这里被挡住：不是「每分钟清零」，是「最近 N 秒」。"""
    limiter = limits.Limiter()
    times, seconds = limits.RULES["login"]
    for i in range(times):
        limiter.check("login", "ip-1", at=1000 + i)
    assert not limiter.check("login", "ip-1", at=1000 + times).ok
    # 最早那几次已经滑出窗口，可以再放一次。
    assert limiter.check("login", "ip-1", at=1000 + seconds + 1).ok


def test_一个来源打满了不影响别人():
    """**绝不做全局计数**：一个人刷得凶，不该让别人登不进来。"""
    limiter = limits.Limiter()
    times, _ = limits.RULES["login"]
    for i in range(times + 3):
        limiter.check("login", "ip-1", at=1000 + i)
    assert limiter.check("login", "ip-2", at=1000).ok


def test_不同动作各算各的():
    limiter = limits.Limiter()
    times, _ = limits.RULES["forgot"]
    for i in range(times):
        limiter.check("forgot", "ip-1", at=1000 + i)
    assert not limiter.check("forgot", "ip-1", at=1000 + times).ok
    assert limiter.check("login", "ip-1", at=1000 + times).ok


def test_被拒的尝试也记账():
    """**这一条是限制器有没有用的分水岭。**

    只记放行的话，一个被挡住的脚本可以无限重试——每次都被拒，每次都不计入，
    于是窗口里永远是空的，它只要一直打下去，撞上正确答案的那一次就进来了。
    """
    limiter = limits.Limiter()
    times, seconds = limits.RULES["login"]
    for i in range(times):
        limiter.check("login", "ip-1", at=1000 + i)
    # 在被拒的状态下继续打，一直打到第一次的窗口快过期。
    for i in range(times):
        assert not limiter.check("login", "ip-1", at=1000 + times + i).ok
    # 此刻最早那一次还在窗口里（它离现在只差 2*times 秒），所以仍然被拒。
    assert not limiter.check("login", "ip-1", at=1000 + 2 * times).ok


def test_成功之后清账():
    """「试了两次想起来了」的正常用户不该带着失败记录过日子。"""
    limiter = limits.Limiter()
    times, _ = limits.RULES["login"]
    for i in range(times):
        limiter.check("login", "ip-1", at=1000 + i)
    assert not limiter.check("login", "ip-1", at=1000 + times).ok
    limiter.forget("login", "ip-1")
    assert limiter.check("login", "ip-1", at=1000 + times + 1).ok


def test_被拒时告诉用户还要等多久():
    """没有这个数，页面只能说「太频繁了」——用户会立刻再点一次。"""
    limiter = limits.Limiter()
    times, seconds = limits.RULES["register"]
    for i in range(times):
        limiter.check("register", "ip-1", at=1000 + i)
    verdict = limiter.check("register", "ip-1", at=1000 + times)
    assert not verdict.ok
    assert 0 < verdict.retry_after <= seconds


def test_连续猛打的时候账本不会无限涨():
    """被拒也记账，所以队列要有上限——不然一个洪水就是一次内存事故。

    上限之上判定不变：它早就在上限之上了。
    """
    limiter = limits.Limiter()
    times, _ = limits.RULES["login"]
    for _i in range(times * 50):
        limiter.check("login", "ip-1", at=1000)
    assert len(limiter._hits["login:ip-1"]) == times * limits.PER_KEY_CAP
    assert not limiter.check("login", "ip-1", at=1000).ok


def test_表满了也不会无限涨(monkeypatch):
    """键是可以被造出来的（每个 IP 一个），所以表要有上限。"""
    monkeypatch.setattr(limits, "MAX_KEYS", 50)
    limiter = limits.Limiter()
    for i in range(limits.MAX_KEYS + 20):
        limiter.check("login", f"ip-{i}", at=1000 + i)
    assert len(limiter._hits) <= limits.MAX_KEYS


def test_最久没动的先被淘汰(monkeypatch):
    """淘汰的是最久没动过的，不是整张表——

    清空整张表等于给攻击者一个「把限制器重置」的动作。
    """
    monkeypatch.setattr(limits, "MAX_KEYS", 40)
    limiter = limits.Limiter()
    limiter.check("login", "old", at=1000)
    for i in range(limits.MAX_KEYS):
        limiter.check("login", f"ip-{i}", at=2000 + i)
    assert "login:old" not in limiter._hits
    assert f"login:ip-{limits.MAX_KEYS - 1}" in limiter._hits


def test_注册比登录严():
    """注册会发信，而信是从我们的域名出去的——受损的是发信域名的信誉。"""
    assert limits.RULES["register"][1] >= clock.HOUR
    assert limits.RULES["register"][0] < limits.RULES["login"][0]
