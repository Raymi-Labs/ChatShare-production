"""identity: JWT decode + session synthesis (anonymization). Pure, no network."""
from gateway.identity import build_session, decode_account_identity, decode_jwt_payload


def test_decode_jwt_payload_valid(make_jwt):
    claims = {"sub": "auth0|abc", "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"}}
    assert decode_jwt_payload(make_jwt(claims))["sub"] == "auth0|abc"


def test_decode_jwt_payload_empty_or_malformed():
    assert decode_jwt_payload("") == {}
    assert decode_jwt_payload("no-dot-here") == {}
    assert decode_jwt_payload("a.!notb64!") == {}


def test_decode_account_identity(make_access_token):
    token = make_access_token(plan_type="plus", email="owner@example.com", name="Owner")
    ident = decode_account_identity(token)
    assert ident["plan_type"] == "plus"
    assert ident["real_email"] == "owner@example.com"
    assert ident["nickname"] == "Owner"


def test_decode_account_identity_unknown_plan(make_jwt):
    # A JWT with no openai auth/profile claims -> plan_type fallback "unknown".
    ident = decode_account_identity(make_jwt({"sub": "x"}))
    assert ident["plan_type"] == "unknown"
    assert ident["real_email"] == ""
    assert ident["nickname"] == ""


def test_build_session_anonymized(make_access_token):
    """匿名 session 的 email 是**合成值**，不是空串，也不是持有者真实邮箱。

    官方前端有一条不变量：user 必须至少有 email 或 phone。两者都空会让它抛错
    （2026-09-13 实测：「User should have either email or phone number, but none
    are present」），而那个异常会带走依赖用户状态的整块 UI —— 组合框左侧「+」
    工具菜单在其中，深度研究入口就是它的一项。
    """
    token = make_access_token(plan_type="pro", account_id="acc-9",
                              email="owner@example.com", name="Real Owner")
    s = build_session(token, anonymize=True)
    assert s["user"]["name"] == "ChatGPT"
    email = s["user"]["email"]
    assert email, "不能为空：官方前端要求 email 或 phone 至少有一个"
    assert email != "owner@example.com", "不能泄漏持有者真实邮箱"
    assert email.endswith("@mirror.invalid"), "保留后缀保证它永远不可达"
    assert s["account"]["planType"] == "pro"
    assert s["account"]["id"] == "acc-9"
    assert s["accessToken"] == ""


def test_anonymized_email_is_stable_across_renders(make_access_token):
    """同一账号两次合成必须得到同一个值 —— 否则 React 水合会不一致（#418）。"""
    token = make_access_token(account_id="acc-9", email="owner@example.com")
    first = build_session(token, anonymize=True)["user"]["email"]
    second = build_session(token, anonymize=True)["user"]["email"]
    assert first == second


def test_anonymized_email_differs_between_users(make_access_token):
    """不同用户得到不同合成值，避免把两个用户显示成同一个身份。

    键取 **user id** 而不是 account id：``/api/auth/session``、client-bootstrap 与
    ``/backend-api/me`` 三处都要给出同一个值（不一致会造成水合不一致），而 user id
    是三者唯一都有的公共标识。
    """
    a = build_session(make_access_token(user_id="u-alpha"), anonymize=True)["user"]["email"]
    b = build_session(make_access_token(user_id="u-beta"), anonymize=True)["user"]["email"]
    assert a != b


def test_build_session_not_anonymized(make_access_token):
    token = make_access_token(email="owner@example.com", name="Real Owner")
    s = build_session(token, anonymize=False)
    assert s["user"]["name"] == "Real Owner"
    assert s["user"]["email"] == "owner@example.com"


def test_build_session_empty():
    assert build_session("") == {}
    assert build_session("not-a-jwt") == {}
