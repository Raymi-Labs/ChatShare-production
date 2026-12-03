"""注册、登录、验证邮箱、找回密码的规则层测试。"""
import asyncio

import pytest

from chatshare import clock
from chatshare.commerce import credits
from chatshare.errors import Conflict, Denied, NotFound
from chatshare.site import auth, passwords, session

PASSWORD = "correct horse battery"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def sent(monkeypatch):
    """拦下真实发信，只记录。SMTP 配置在测试里是空的。"""
    outbox: list[tuple[str, str]] = []

    async def fake_verify(to, link):
        outbox.append((to, link))

    async def fake_reset(to, link):
        outbox.append((to, link))

    monkeypatch.setattr(auth.mailer, "send_verify", fake_verify)
    monkeypatch.setattr(auth.mailer, "send_reset", fake_reset)
    return outbox


def _token_from(link: str) -> str:
    return link.split("token=", 1)[1]


# ---------------------------------------------------------------- 密码格式

def test_散列格式与老项目一致():
    """迁移过来的老用户靠这个格式登进来。改了它，全部老用户登不上。"""
    stored = passwords.hash_password("x")
    algo, iters, salt_hex, hash_hex = stored.split("$")
    assert algo == "pbkdf2_sha256"
    assert iters == "100000"
    assert len(salt_hex) == 32 and len(hash_hex) == 64


def test_能认出老项目散出来的密码():
    """用老项目的算法现场散一个，新代码必须认。"""
    import hashlib

    salt = bytes.fromhex("00112233445566778899aabbccddeeff")
    dk = hashlib.pbkdf2_hmac("sha256", b"old-password", salt, 100_000)
    stored = f"pbkdf2_sha256$100000${salt.hex()}${dk.hex()}"

    assert passwords.verify_password("old-password", stored)
    assert not passwords.verify_password("wrong", stored)


def test_坏掉的散列串不会抛异常():
    for broken in ("", "garbage", "a$b$c", "pbkdf2_sha256$x$y$z"):
        assert passwords.verify_password("x", broken) is False


def test_旧迭代数的散列会被标记为需要升级():
    assert passwords.needs_rehash("pbkdf2_sha256$1000$aa$bb")
    assert not passwords.needs_rehash(passwords.hash_password("x"))


def test_密码只挡太短和太长():
    """PRD 第 17 题：不设强度要求。"""
    assert passwords.password_problem("a" * 8) is None
    assert passwords.password_problem("short") is not None
    assert passwords.password_problem("a" * 129) is not None


def test_邮箱归一化():
    assert passwords.normalize_email("  A@Example.COM ") == "a@example.com"


def test_邮箱格式只挡明显不对的():
    assert passwords.email_problem("a@b.com") is None
    for bad in ("", "nope", "@x.com", "x@"):
        assert passwords.email_problem(bad) is not None


# ---------------------------------------------------------------- 注册

def test_注册后能登录(db, sent):
    run(auth.register(db, "New@Example.com", PASSWORD))
    result = run(auth.login(db, "new@example.com", PASSWORD))
    assert result.sid
    assert sent[0][0] == "new@example.com"


def test_同一邮箱不能注册两次(db, sent):
    run(auth.register(db, "a@example.com", PASSWORD))
    with pytest.raises(Conflict):
        run(auth.register(db, "A@Example.com", PASSWORD))


def test_验证邮箱后到账十次体验(db, sent):
    """PRD 第 57 题：验证后自动发放，不需要用户去领。"""
    user = run(auth.register(db, "a@example.com", PASSWORD))
    token = _token_from(sent[0][1])

    assert run(credits.balance(db, user, now=clock.now())) == 0
    run(auth.verify_email(db, token))
    assert run(credits.balance(db, user, now=clock.now())) == 10


def test_同一封验证信号只能用一次(db, sent):
    run(auth.register(db, "a@example.com", PASSWORD))
    token = _token_from(sent[0][1])

    run(auth.verify_email(db, token))
    with pytest.raises(Conflict):
        run(auth.verify_email(db, token))
    # 而且没有重复发放
    user = run(auth.login(db, "a@example.com", PASSWORD)).user_id
    assert run(credits.balance(db, user, now=clock.now())) == 10


def test_过期的验证链接被拒(db, sent):
    run(auth.register(db, "a@example.com", PASSWORD))
    token = _token_from(sent[0][1])

    with clock.frozen(clock.now() + auth.VERIFY_TTL + 1):
        with pytest.raises(Denied):
            run(auth.verify_email(db, token))


def test_不存在的验证令牌被拒(db, sent):
    with pytest.raises(NotFound):
        run(auth.verify_email(db, "no-such-token"))


# ---------------------------------------------------------------- 登录

def test_密码不对与账号不存在说同一句话(db, sent):
    """区分开就等于送出一个查号器。"""
    run(auth.register(db, "a@example.com", PASSWORD))

    with pytest.raises(Denied) as wrong_pw:
        run(auth.login(db, "a@example.com", "wrong-password-x"))
    with pytest.raises(Denied) as no_user:
        run(auth.login(db, "nobody@example.com", PASSWORD))
    assert str(wrong_pw.value) == str(no_user.value)


def test_登录成功与失败都留痕(db, sent):
    """PRD 第 84 题。而且不存明文 IP，只存摘要。"""
    run(auth.register(db, "a@example.com", PASSWORD))
    run(auth.login(db, "a@example.com", PASSWORD, ip_digest="deadbeef"))
    with pytest.raises(Denied):
        run(auth.login(db, "a@example.com", "wrong-password-x"))

    with db.read() as conn:
        rows = conn.execute("SELECT ok, ip_digest FROM login_events ORDER BY id").fetchall()
    assert [r["ok"] for r in rows] == [1, 0]
    assert rows[0]["ip_digest"] == "deadbeef"


def test_待注销的账号登不上(db, sent):
    user = run(auth.register(db, "a@example.com", PASSWORD))
    run(auth.request_deletion(db, user))
    with pytest.raises(Denied):
        run(auth.login(db, "a@example.com", PASSWORD))


# ---------------------------------------------------------------- 会话

def test_登录态在三十天内有效(db, sent):
    run(auth.register(db, "a@example.com", PASSWORD))
    result = run(auth.login(db, "a@example.com", PASSWORD))
    assert result.expires_at == clock.now() + 30 * clock.DAY


def test_有活动就顺延(db, sent):
    """滑动有效期。不写 last_seen 的话，活跃用户也会被硬性下线。"""
    run(auth.register(db, "a@example.com", PASSWORD))
    result = run(auth.login(db, "a@example.com", PASSWORD))

    with clock.frozen(clock.now() + session.TOUCH_INTERVAL + 1):
        assert run(session.resolve(db, result.sid)) is not None
        with db.read() as conn:
            expires = conn.execute("SELECT expires_at FROM user_sessions WHERE sid=?",
                                   (result.sid,)).fetchone()[0]
        assert expires == clock.now() + 30 * clock.DAY


def test_三十天没活动就过期(db, sent):
    run(auth.register(db, "a@example.com", PASSWORD))
    result = run(auth.login(db, "a@example.com", PASSWORD))

    with clock.frozen(clock.now() + 30 * clock.DAY + 1):
        assert run(session.resolve(db, result.sid)) is None


def test_退出后会话立刻失效(db, sent):
    run(auth.register(db, "a@example.com", PASSWORD))
    result = run(auth.login(db, "a@example.com", PASSWORD))

    run(auth.logout(db, result.sid))
    assert run(session.resolve(db, result.sid)) is None


def test_改密码把其他设备全部下线(db, sent):
    """老项目靠令牌里的密码版本号达到同样效果。"""
    user = run(auth.register(db, "a@example.com", PASSWORD))
    phone = run(auth.login(db, "a@example.com", PASSWORD))
    laptop = run(auth.login(db, "a@example.com", PASSWORD))

    run(auth.change_password(db, user, PASSWORD, "a whole new passphrase"))

    assert run(session.resolve(db, phone.sid)) is None
    assert run(session.resolve(db, laptop.sid)) is None


def test_改密码要先给对当前密码(db, sent):
    user = run(auth.register(db, "a@example.com", PASSWORD))
    with pytest.raises(Denied):
        run(auth.change_password(db, user, "not-the-password", "a whole new passphrase"))
    # 密码没被改掉
    assert run(auth.login(db, "a@example.com", PASSWORD)).sid


def test_认不出的会话编号返回None而不是抛异常(db):
    assert run(session.resolve(db, "no-such-sid")) is None
    assert run(session.resolve(db, "")) is None


# ---------------------------------------------------------------- 找回密码

def test_找回密码对不存在的邮箱也返回成功(db, sent):
    """否则这个接口就成了「这个邮箱注册没有」的查询器。"""
    run(auth.request_reset(db, "nobody@example.com"))
    assert sent == []


def test_重置链接能改密码并且只能改一次(db, sent):
    run(auth.register(db, "a@example.com", PASSWORD))
    sent.clear()
    run(auth.request_reset(db, "a@example.com"))
    token = _token_from(sent[0][1])

    run(auth.reset_password(db, token, "a whole new passphrase"))
    assert run(auth.login(db, "a@example.com", "a whole new passphrase")).sid

    with pytest.raises(Conflict):
        run(auth.reset_password(db, token, "another passphrase entirely"))


def test_重置密码把全部会话下线(db, sent):
    """重置的常见场景就是「号可能被人拿了」。留着旧会话等于没重置。"""
    run(auth.register(db, "a@example.com", PASSWORD))
    old = run(auth.login(db, "a@example.com", PASSWORD))

    sent.clear()
    run(auth.request_reset(db, "a@example.com"))
    run(auth.reset_password(db, _token_from(sent[0][1]), "a whole new passphrase"))

    assert run(session.resolve(db, old.sid)) is None


def test_过期的重置链接被拒(db, sent):
    run(auth.register(db, "a@example.com", PASSWORD))
    sent.clear()
    run(auth.request_reset(db, "a@example.com"))
    token = _token_from(sent[0][1])

    with clock.frozen(clock.now() + auth.RESET_TTL + 1):
        with pytest.raises(Denied):
            run(auth.reset_password(db, token, "a whole new passphrase"))


def test_只能下线自己的会话(db, sent):
    """会话编号是账户页传上来的。不校验归属的话，任何登录用户都能拿一个编号
    去下线别人的会话——编号是随机的、猜不到，但访问控制不该靠「猜不到」。"""
    run(auth.register(db, "a@example.com", PASSWORD))
    run(auth.register(db, "b@example.com", PASSWORD))
    alice = run(auth.login(db, "a@example.com", PASSWORD))
    bob = run(auth.login(db, "b@example.com", PASSWORD))

    revoked = run(session.revoke(db, bob.sid, "user_revoked", user_id=alice.user_id))

    assert revoked == 0, "不该碰到别人的会话"
    assert run(session.resolve(db, bob.sid)) is not None

    assert run(session.revoke(db, bob.sid, "user_revoked", user_id=bob.user_id)) == 1
    assert run(session.resolve(db, bob.sid)) is None


def test_退出登录不需要指定归属(db, sent):
    """登出用的是请求里带着的那个会话，本来就是自己的。"""
    run(auth.register(db, "a@example.com", PASSWORD))
    result = run(auth.login(db, "a@example.com", PASSWORD))

    assert run(session.revoke(db, result.sid, "logout")) == 1
    assert run(session.resolve(db, result.sid)) is None
