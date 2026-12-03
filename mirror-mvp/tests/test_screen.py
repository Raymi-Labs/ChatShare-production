"""What must not reach the browser, and what deliberately does.

V3-1 was cancelled, so the interesting assertions here are the *inverted* ones:
the owner's name, email and ids have to arrive intact. If someone re-adds
projection, those are the tests that fail.
"""
from __future__ import annotations

import base64
import json
import time

from mirror.screen import Screener, stand_in_token

ACCOUNT = "0f8b1c2d-3e4a-5b6c-7d8e-9f0a1b2c3d4e"
TOKEN = "eyJhbGciOiJSUzI1NiJ9.realsecret.signature"
OWNER = "owner@example.com"


def screener() -> Screener:
    return Screener(TOKEN, ACCOUNT)


def scrub(text: str) -> str:
    return screener().scrub(text)


def test_owner_identity_is_passed_through_untouched() -> None:
    """The V3-1 decision, locked. A passenger sees the account's own name and
    address on purpose: feature gating and session isolation are the protections,
    not obscuring a name."""
    body = ('<div aria-label="zed Free, open profile menu">zed</div>'
            f'<script>{{"user":{{"name":"zed","email":"{OWNER}","id":"user-real"}},'
            '"greeting":"Hey, 李雷. Ready to dive in?"}</script>')
    assert scrub(body) == body


def test_owner_name_inside_prose_is_passed_through() -> None:
    body = '{"content":{"parts":["帮我看看 zed 这个变量"]}}'
    assert scrub(body) == body


def test_credentials_never_survive() -> None:
    body = ('{"accessToken":"%s","sessionToken":"sess-abc","refreshToken":"rt-xyz",'
            '"idToken":"id-1"}' % TOKEN)
    out = scrub(body)
    assert TOKEN not in out and "sess-abc" not in out and "rt-xyz" not in out
    assert "id-1" not in out
    assert '"sessionToken":""' in out
    assert f'"accessToken":"{screener().stand_in()}"' in out


def test_stand_in_is_shaped_and_stable() -> None:
    """Shaped, because a blank token reads to the frontend as "logged out" and one
    it cannot parse invites retry loops — it reads `exp` off the JWT. Stable
    within the hour, because an identity that moves makes the frontend reload."""
    hour = (int(time.time()) // 3600) * 3600
    assert stand_in_token(ACCOUNT, hour) == screener().stand_in()
    assert stand_in_token(ACCOUNT, hour).count(".") == 2
    assert stand_in_token(ACCOUNT, hour) != stand_in_token("other", hour)


def _claims(token: str) -> dict:
    segment = token.split(".")[1]
    segment += "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(segment))


def _jwt(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return "eyJhbGciOiJSUzI1NiJ9.%s.real-signature" % (
        base64.urlsafe_b64encode(raw).decode().rstrip("="))


def test_stand_in_carries_the_identity_the_page_checks() -> None:
    """The page refuses to send a request whose bearer lacks the user it has in
    its own store (chunk 204542's `eI`), and that refusal is silent: the hosted
    widget area reads 「无法打开 应用」 with zero network requests (measured
    2026-10-18). The stand-in must therefore carry the real token's identity
    claims — and only those; the real signature must never appear."""
    real = _jwt({"iat": 1, "exp": 2,
                 "https://api.openai.com/auth": {
                     "chatgpt_account_id": ACCOUNT,
                     "user_id": "user-real",
                     "chatgpt_account_user_id": "user-real",
                     "amr": ["pwd"],
                 }})
    stand_in = Screener(real, ACCOUNT).stand_in()
    claims = _claims(stand_in)["https://api.openai.com/auth"]
    assert claims["chatgpt_account_id"] == ACCOUNT
    assert claims["user_id"] == "user-real"
    assert "amr" not in claims  # only the identity fields move across
    assert "real-signature" not in stand_in
    assert real not in stand_in


def test_stand_in_identity_survives_a_refresh_and_a_bad_token(monkeypatch) -> None:
    """A refreshed token keeps the same user, so the stand-in stays identical;
    an unparseable token must fall back to the old shape rather than crash."""
    monkeypatch.setattr("mirror.screen.time.time", lambda: 1_800_000_000)
    first = _jwt({"https://api.openai.com/auth": {"user_id": "user-real"}})
    second = _jwt({"https://api.openai.com/auth": {"user_id": "user-real"},
                   "iat": 99})
    box = {"token": first}
    mover = Screener(lambda: box["token"], ACCOUNT)
    before = mover.stand_in()
    box["token"] = second
    assert mover.stand_in() == before
    assert _claims(before)["https://api.openai.com/auth"]["user_id"] == "user-real"
    assert "https://api.openai.com/auth" not in _claims(screener().stand_in())


def test_egress_address_is_blanked_in_both_shapes() -> None:
    """Measured on the live page, and the pair matters: the occurrence that was
    actually leaking is the **escaped** one, because `statsigContext` arrives as
    a JSON document serialised into a string. Keying on the plain form alone
    misses it — which is what the first attempt at this did."""
    plain = '{"session":{"ip":"2001:db8:1:2::3","country":"US"}}'
    escaped = ('{"blob":"{\\"email\\":\\"%s\\",\\"ip\\":\\"2001:db8:1:2::3\\",'
               '\\"userAgent\\":\\"Mozilla/5.0\\"}"}' % OWNER)
    for shape in (plain, escaped):
        out = scrub(shape)
        assert "2001:db8" not in out, shape
        assert "US" in out or "Mozilla/5.0" in out, "只遮地址，别的字段别拆"


def test_connecting_ip_key_is_covered_too() -> None:
    """`cfConnectingIp` sits beside `ip` in the same document under a different
    name, and it is the same address."""
    out = scrub('{"cfConnectingIp":"203.0.113.9","userRegion":"Virginia"}')
    assert "203.0.113.9" not in out
    assert '"userRegion":"Virginia"' in out


def test_empty_initial_token_still_scrubs() -> None:
    """槽位号导出的 access_token 就是空串；凭据字段不能因此放行。

    脱敏按字段名工作，与「有没有拿到真实 token」无关。
    """
    empty = Screener("", ACCOUNT)
    body = '{"accessToken":"real-token-value","sessionToken":"sess-real"}'
    assert empty.needs_work(body)
    out = empty.scrub(body)
    assert "real-token-value" not in out and "sess-real" not in out
    assert f'"accessToken":"{empty.stand_in()}"' in out


def test_rotation_uses_the_current_token() -> None:
    """刷新过的 token 会被替换，而不是只认构造时的那一枚。"""
    box = {"token": "first-secret"}
    rotated = Screener(lambda: box["token"], ACCOUNT)
    assert "first-secret" not in rotated.scrub('{"x":"first-secret"}')
    box["token"] = "second-secret"
    assert rotated.needs_work("second-secret")
    assert "second-secret" not in rotated.scrub('{"x":"second-secret"}')


def test_untouched_bodies_are_skipped() -> None:
    """The gate in front of the work: most bodies carry neither a credential nor
    our address, and are passed through without being decoded."""
    body = '{"conversations":[{"id":"abc","title":"今天天气"}]}'
    assert not screener().needs_work(body)
    assert not screener().needs_work_bytes(body.encode())
    assert screener().needs_work_bytes(TOKEN.encode())
    assert screener().needs_work_bytes(b'{"cfConnectingIp":"203.0.113.9"}')
