"""Onboarding's real protocol decisions with deterministic upstream responses."""

import json

import pytest
from mirror.cookies import Jar
from mirror.import_validation import CHECK_PATH, Rejected, validate

PROFILE = {
    "user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/150.0.0.0 Safari/537.36",
    "fingerprint": "chrome150",
    "platform": "Linux x86_64",
    "locale": "zh-CN",
    "timezone": "America/New_York",
    "screen_width": 1440,
    "screen_height": 1000,
    "viewport_width": 1400,
    "viewport_height": 900,
    "hardware_concurrency": 4,
    "pixel_ratio": 1.0,
    "device_id": "device-fixture",
    "dark_mode": False,
    "app_name": "chatgpt.com",
}
COOKIE = "__Secure-next-auth.session-token"


class Response:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status

    async def stream(self):
        yield (
            self.body if isinstance(self.body, str) else json.dumps(self.body)
        ).encode()

    async def close(self):
        pass


class FakeGate:
    def __init__(self, settings):
        self.settings = settings
        self.jar = Jar(settings.cookies, expires=settings.cookie_expires)
        self.paths = []
        self.closed = False
        self.responses = {
            "/api/auth/session": {
                "account": {"id": "account-1"},
                "user": {"id": "user-1"},
            },
            "/backend-api/me": {
                "id": "user-1",
                "email": "sample@example.test",
                "account_id": "account-1",
            },
            CHECK_PATH: {"accounts": {"account-1": {"account": {"plan_type": "plus"}}}},
            "/backend-api/conversations?limit=1": {"items": []},
            "/cdn-cgi/trace": "ip=192.0.2.8\n",
        }

    def cookies(self):
        return self.jar.header()

    async def open(self, **kwargs):
        path = kwargs["url"].removeprefix("https://chatgpt.com")
        self.paths.append(path)
        self.jar.learn(
            [COOKIE + "=refreshed-fixture; Path=/; Secure"], "https://chatgpt.com/"
        )
        answer = self.responses[path]
        return answer if isinstance(answer, Response) else Response(answer)

    async def aclose(self):
        self.closed = True


async def run(change=None, **kwargs):
    gates = []

    def factory(settings):
        gate = FakeGate(settings)
        gates.append(gate)
        if change:
            change(gate)
        return gate

    result = await validate(
        {},
        PROFILE,
        {"oai-did": "device-fixture", COOKIE: "captured-fixture"},
        kwargs.get("proxy", "socks5h://relay.test:1080"),
        kwargs.get("expected", "account-1"),
        kwargs.get("tier", "plus"),
        "192.0.2.8",
        gate_factory=factory,
    )
    return result, gates[0]


async def test_new_identity_full_protocol_and_refreshed_checkpoint():
    proof, gate = await run(expected="")
    assert proof["identity"] == {
        "account_id": "account-1",
        "user_id": "user-1",
        "email": "sample@example.test",
        "plan": "plus",
    }
    assert proof["jar"][COOKIE] == "refreshed-fixture" and gate.closed
    assert gate.paths == list(gate.responses)
    assert gate.settings.proxy == "socks5h://relay.test:1080"
    assert (
        gate.settings.client.platform == "Linux x86_64"
        and gate.settings.fingerprint == "chrome150"
    )


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("email", "", "guest_or_identity_missing"),
        ("id", "ua-guest", "guest_or_identity_missing"),
        ("account_id", "wrong", "guest_or_identity_missing"),
    ],
)
async def test_me_identity_required(field, value, error):
    with pytest.raises(Rejected, match=error):
        await run(lambda g: g.responses["/backend-api/me"].update({field: value}))


@pytest.mark.parametrize(
    "plan,error",
    [("guest", "guest_or_free"), ("free", "guest_or_free"), ("pro", "plan_mismatch")],
)
async def test_guest_free_and_tier_refused(plan, error):
    with pytest.raises(Rejected, match=error):
        await run(
            lambda g: g.responses[CHECK_PATH]["accounts"]["account-1"][
                "account"
            ].update(plan_type=plan)
        )


@pytest.mark.parametrize("status", [401, 403, 429, 500])
async def test_conversations_must_be_readable(status):
    with pytest.raises(Rejected, match="upstream_http_" + str(status)):
        await run(
            lambda g: g.responses.update(
                {"/backend-api/conversations?limit=1": Response({}, status)}
            )
        )


async def test_wrong_account_and_direct_and_exit_refused():
    with pytest.raises(Rejected, match="account_mismatch"):
        await run(expected="other")
    with pytest.raises(Rejected, match="slot_egress_missing"):
        await run(proxy="")
    with pytest.raises(Rejected, match="exit_ip_mismatch"):
        await run(lambda g: g.responses.update({"/cdn-cgi/trace": "ip=192.0.2.9\n"}))


async def test_failed_refresh_and_device_cookie_deletion_refused():
    with pytest.raises(Rejected, match="session_dead"):
        await run(
            lambda g: g.responses["/api/auth/session"].update(
                error="RefreshAccessTokenError"
            )
        )
    with pytest.raises(Rejected, match="device_mismatch"):
        await run(
            lambda g: g.jar.learn(["oai-did=; Max-Age=0"], "https://chatgpt.com/")
        )


async def test_validation_preserves_rotated_expiry(monkeypatch):
    import mirror.cookies as cookies
    monkeypatch.setattr(cookies.time, "time", lambda: 100)
    original = FakeGate.open
    async def rotating(self, **kwargs):
        result = await original(self, **kwargs)
        self.jar.learn([COOKIE + "=rotation; Path=/; Max-Age=1"])
        return result
    monkeypatch.setattr(FakeGate, "open", rotating)
    proof, gate = await run()
    assert proof["cookie_expires"][COOKIE] == 101
    monkeypatch.setattr(cookies.time, "time", lambda: 102)
    resumed = Jar(proof["jar"], expires=proof["cookie_expires"])
    assert not resumed.get(COOKIE) and not gate.jar.get(COOKIE)


async def test_rejection_reports_observed_identity_without_credentials():
    with pytest.raises(Rejected) as error:
        await run(expected='different-account')
    assert str(error.value) == 'account_mismatch'
    assert error.value.actual == {'account_id': 'account-1', 'email': 'sample@example.test', 'plan': 'plus'}
    assert 'fixture' not in json.dumps(error.value.actual)
    with pytest.raises(Rejected) as error:
        await validate({}, PROFILE, {'oai-did': 'device-fixture', COOKIE: 'captured-fixture'},
                       'socks5h://relay.test:1080', 'account-1', 'plus', '192.0.2.8',
                       expected_email='other@example.test', gate_factory=FakeGate)
    assert str(error.value) == 'email_mismatch' and error.value.actual['plan'] == 'plus'

async def test_public_free_requires_authenticated_identity_and_explicit_permission():
    def factory(settings):
        gate=FakeGate(settings)
        gate.responses[CHECK_PATH]['accounts']['account-1']['account']['plan_type']='free'
        return gate
    args=({},PROFILE,{'oai-did':'device-fixture',COOKIE:'captured-fixture'},'socks5h://relay.test:1080','account-1','free','192.0.2.8')
    with pytest.raises(Rejected,match='guest_or_free'):
        await validate(*args,gate_factory=factory)
    proof=await validate(*args,gate_factory=factory,allow_free=True)
    assert proof['identity']['plan']=='free'
    def guest(settings):
        g=factory(settings);g.responses['/backend-api/me']['id']='ua-anonymous';return g
    with pytest.raises(Rejected):await validate(*args,gate_factory=guest,allow_free=True)
