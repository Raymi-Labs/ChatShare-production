import pytest
from mirror.accounts import Account, StaticAccounts
from mirror.config import Settings
from mirror.cookie_checkpoint import CheckpointJar
from mirror.pool import Pool

COOKIE = "__Secure-next-auth.session-token"


def test_disk_restart_rotation_deletion_expiry_and_version_isolation(
    tmp_path, monkeypatch
):
    import mirror.cookies as cookies

    monkeypatch.setattr(cookies.time, "time", lambda: 100)

    def open(version=1, account="one"):
        return CheckpointJar(
            {COOKIE: "captured", "old": "yes"},
            "https://chatgpt.com/",
            str(tmp_path),
            account,
            version,
            1,
        )

    jar = open()
    jar.learn(
        [
            COOKIE + ".0=rotated; Path=/; Max-Age=300",
            "old=; Path=/; Max-Age=0",
            "short=x; Path=/; Max-Age=10",
        ]
    )
    assert jar.path.stat().st_mode & 0o777 == 0o600
    jar.close()
    resumed = open()
    assert (
        resumed.get(COOKIE + ".0") == "rotated"
        and not resumed.get(COOKIE)
        and not resumed.get("old")
    )
    monkeypatch.setattr(cookies.time, "time", lambda: 111)
    assert not resumed.get("short")
    resumed.close()
    for kwargs in ({"version": 2}, {"account": "other"}):
        isolated = open(**kwargs)
        assert isolated.get(COOKIE) == "captured"
        isolated.close()
    resumed = open()
    resumed.learn([COOKIE + ".0=; Max-Age=0; Path=/"])
    resumed.close()
    final = open()
    assert not any("session-token" in k for k in final.snapshot())
    final.close()


def test_checkpoint_failure_does_not_publish_or_leak(tmp_path, monkeypatch):
    jar = CheckpointJar(
        {COOKIE: "captured"}, "https://chatgpt.com/", str(tmp_path), "one", 1, 1
    )
    monkeypatch.setattr(
        "mirror.cookie_checkpoint.os.replace",
        lambda *a: (_ for _ in ()).throw(OSError("private-data")),
    )
    with pytest.raises(RuntimeError, match="^cookie checkpoint unavailable$"):
        jar.learn([COOKIE + "=rotated; Path=/"])
    assert jar.get(COOKIE) == "captured"


async def test_pool_uses_checkpoint_after_probe_cookie_learning_and_restart(tmp_path):
    template = Settings(
        upstream_origin="http://127.0.0.1:1",
        proxy=None,
        cookies={},
        user_agent="fixture",
        originator="",
        state_dir=str(tmp_path),
    )
    account = Account("a", cookies={COOKIE: "old"}, version=3, binding_version=2)
    pool = Pool(template, StaticAccounts([account]))
    worker = pool._build(account)
    worker.gate.jar.learn([COOKIE + "=new; Path=/"], "http://127.0.0.1:1/")
    await worker.gate.aclose()
    await pool.aclose()
    restarted = Pool(template, StaticAccounts([account]))
    restored = restarted._build(account)
    assert restored.gate.jar.get(COOKIE) == "new"
    await restored.gate.aclose()
    await restarted.aclose()


@pytest.mark.parametrize("bad", ["corrupt", "readable", "symlink"])
def test_checkpoint_refuses_corruption_and_unprotected_files(tmp_path, bad):
    jar = CheckpointJar(
        {COOKIE: "captured"}, "https://chatgpt.com/", str(tmp_path), "one", 1, 1
    )
    if bad == "symlink":
        target = tmp_path / "untrusted.json"
        target.write_text("{}")
        jar.path.symlink_to(target)
    else:
        jar.path.write_text("not-json" if bad == "corrupt" else "{}")
        jar.path.chmod(0o600 if bad == "corrupt" else 0o644)
    jar.close()
    with pytest.raises(RuntimeError, match="^cookie checkpoint unavailable$"):
        CheckpointJar(
            {COOKIE: "captured"}, "https://chatgpt.com/", str(tmp_path), "one", 1, 1
        )


async def test_checkpoint_write_failure_closes_http_response_and_releases_gate(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from curl_cffi.requests import Headers
    from mirror.upstream import Gate

    gate = Gate(
        Settings(
            upstream_origin="https://chatgpt.com",
            proxy=None,
            cookies={},
            user_agent="test",
            originator="",
        )
    )
    gate.jar = CheckpointJar(
        {COOKIE: "captured"}, "https://chatgpt.com/", str(tmp_path), "one", 1, 1
    )
    response = SimpleNamespace(
        status_code=200,
        headers=Headers({"set-cookie": COOKIE + "=rotated; Path=/"}),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr(gate._session, "request", AsyncMock(return_value=response))
    monkeypatch.setattr(
        gate.jar,
        "_save",
        lambda: (_ for _ in ()).throw(RuntimeError("cookie checkpoint unavailable")),
    )
    try:
        with pytest.raises(RuntimeError, match="cookie checkpoint unavailable"):
            await gate.open(
                method="GET", url="https://chatgpt.com/", headers={}, body=b""
            )
        assert gate._leases == 0 and gate.jar.get(COOKIE) == "captured"
        response.aclose.assert_awaited_once()
    finally:
        await gate.aclose()


@pytest.mark.parametrize("change", ["delete", "rotate"])
async def test_binding_change_keeps_current_cookies_and_retires_old_writer(tmp_path, monkeypatch, change):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from mirror.upstream import Gate
    template = Settings(upstream_origin="http://127.0.0.1:1", proxy=None,
                        cookies={}, user_agent="test", originator="", state_dir=str(tmp_path))
    account = Account("a", cookies={COOKIE: "capture"}, version=3, binding_version=2)
    registry = StaticAccounts([account])
    pool = Pool(template, registry)
    monkeypatch.setattr(Gate, "prime", AsyncMock())
    first = await pool.worker("a")
    value = "" if change == "delete" else "rotated"
    first.gate.jar.learn([COOKIE + "=" + value + "; Path=/"], template.upstream_origin + "/")
    registry._by_id["a"] = replace(account, binding_version=3)
    second = await pool.worker("a")
    assert first.gate is not second.gate
    assert second.gate.jar.get(COOKIE) == value
    with pytest.raises(RuntimeError, match="retired"):
        first.gate.jar.learn(["ui=changed; Path=/"], template.upstream_origin + "/")
    await pool.aclose()
    restarted = Pool(template, registry)
    assert (await restarted.worker("a")).gate.jar.get(COOKIE) == value
    registry._by_id["a"] = replace(account, version=4, binding_version=4)
    assert (await restarted.worker("a")).gate.jar.get(COOKIE) == "capture"
    await restarted.aclose()


def test_second_writer_rejected_even_in_same_process(tmp_path):
    from mirror.cookie_checkpoint import CheckpointWriter
    owner = CheckpointWriter(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="already active"):
            CheckpointWriter(tmp_path)
        CheckpointJar({}, "https://chatgpt.com/", tmp_path, "a", 1, 1, writer=owner)
        with pytest.raises(RuntimeError, match="already active"):
            CheckpointJar({}, "https://chatgpt.com/", tmp_path, "a", 1, 1, writer=owner)
    finally:
        owner.close()


def test_initial_expiry_survives_first_service_and_restart(tmp_path, monkeypatch):
    import mirror.cookies as cookies
    monkeypatch.setattr(cookies.time, "time", lambda: 100)
    jar = CheckpointJar({COOKIE: "value"}, "https://chatgpt.com/", tmp_path, "a", 1, 1,
                        expires={COOKIE: 101})
    jar.learn(["ui=yes; Path=/"])
    jar.close()
    monkeypatch.setattr(cookies.time, "time", lambda: 102)
    restored = CheckpointJar({COOKIE: "value"}, "https://chatgpt.com/", tmp_path, "a", 1, 2,
                             expires={COOKIE: 101})
    assert not restored.get(COOKIE)
    restored.close()


def test_legacy_binding_checkpoint_requires_new_credential_version(tmp_path):
    import hashlib
    import json
    root = tmp_path / "cookie-checkpoints"
    root.mkdir(mode=0o700)
    identity = {"account_id": "a", "version": 3, "binding_version": 2,
                "origin": "https://chatgpt.com/"}
    path = root / (hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest() + ".json")
    path.write_text(json.dumps({"identity": identity, "cookies": {}, "expires": {}}))
    path.chmod(0o600)
    with pytest.raises(RuntimeError, match="requires revalidation"):
        CheckpointJar({COOKIE: "old-capture"}, identity["origin"], tmp_path, "a", 3, 4)
    renewed = CheckpointJar({COOKIE: "new-capture"}, identity["origin"], tmp_path, "a", 4, 4)
    assert renewed.get(COOKIE) == "new-capture"
    assert path.exists()
    renewed.close()


@pytest.mark.parametrize("close_first", [True, False], ids=["handoff", "close-contender"])
async def test_shared_writer_rejects_second_pool_without_revoking_first(tmp_path, monkeypatch, close_first):
    from unittest.mock import AsyncMock

    import httpx
    from mirror.accounts import AccountSourceUnavailable
    from mirror.app import create_app
    from mirror.cookie_checkpoint import CheckpointWriter
    from mirror.upstream import Gate

    from tests.conftest import as_seat

    template = Settings(upstream_origin="http://127.0.0.1:1", proxy=None, cookies={},
                        user_agent="test", originator="", state_dir=str(tmp_path))
    account = Account("a", cookies={COOKIE: "capture"}, version=1)
    first = Pool(template, StaticAccounts([account]))
    second = Pool(template, StaticAccounts([account]))
    prime = AsyncMock()
    monkeypatch.setattr(Gate, "prime", prime)
    key = str(tmp_path.resolve())
    writer = first._cookie_writer
    try:
        assert second._cookie_writer is writer
        assert CheckpointWriter._shared[key] == (writer, 2)
        # Exercise the actual OS lock even though acquire shares it in-process.
        with pytest.raises(RuntimeError, match="writer already active"):
            CheckpointWriter(tmp_path)
        worker = await first.worker("a")
        with pytest.raises(AccountSourceUnavailable, match="account already served by another pool"):
            await second.worker("a")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(second)),
                                    base_url="http://mirror.test") as client:
            response = await client.get("/backend-api/conversation/init", headers=as_seat("seat-1", account="a"))
        assert response.status_code == 503
        assert response.json()["error"] == "authorization_unavailable"
        # Logging v2: the body also carries the request number shown in X-Request-ID.
        assert response.json()["request_id"] == response.headers["x-request-id"]
        assert set(response.json()) == {"error", "request_id"}
        assert prime.await_count == 1
        assert await first.worker("a") is worker
        worker.gate.jar.learn([COOKIE + "=rotated; Path=/"], template.upstream_origin + "/")
        assert worker.gate.jar.path.is_file()
        assert worker.gate.jar.get(COOKIE) == "rotated"
        if close_first:
            await first.aclose()
            assert CheckpointWriter._shared[key] == (writer, 1)
            successor = await second.worker("a")
            assert successor.gate.jar.get(COOKIE) == "rotated"
            with pytest.raises(RuntimeError, match="writer retired"):
                worker.gate.jar.learn(["late=yes; Path=/"], template.upstream_origin + "/")
            successor.gate.jar.learn(["current=yes; Path=/"], template.upstream_origin + "/")
            await second.aclose()
        else:
            await second.aclose()
            assert CheckpointWriter._shared[key] == (writer, 1)
            worker.gate.jar.learn(["current=yes; Path=/"], template.upstream_origin + "/")
            await first.aclose()
        assert key not in CheckpointWriter._shared
        assert writer.handle.closed
        # A previously closed Pool can acquire again and restore the real file.
        restored = await second.worker("a")
        assert restored.gate.jar.get(COOKIE) == "rotated"
        assert restored.gate.jar.get("current") == "yes"
        await second.aclose()
        fresh = Pool(template, StaticAccounts([account]))
        try:
            assert (await fresh.worker("a")).gate.jar.get(COOKIE) == "rotated"
        finally:
            await fresh.aclose()
    finally:
        await first.aclose()
        await second.aclose()
    assert key not in CheckpointWriter._shared


async def test_shared_writer_allows_distinct_accounts_and_releases_only_owner(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from mirror.cookie_checkpoint import CheckpointWriter
    from mirror.upstream import Gate

    template = Settings(upstream_origin="http://127.0.0.1:1", proxy=None, cookies={},
                        user_agent="test", originator="", state_dir=str(tmp_path))
    registry = StaticAccounts([Account("a"), Account("b")])
    first, second = Pool(template, registry), Pool(template, registry)
    monkeypatch.setattr(Gate, "prime", AsyncMock())
    try:
        one, two = await first.worker("a"), await second.worker("b")
        assert one.gate.jar.path != two.gate.jar.path
        one.gate.jar.learn(["ui=one; Path=/"], template.upstream_origin + "/")
        two.gate.jar.learn(["ui=two; Path=/"], template.upstream_origin + "/")
        await first.aclose()
        two.gate.jar.learn(["ui=three; Path=/"], template.upstream_origin + "/")
        assert two.gate.jar.get("ui") == "three"
        assert (await second.worker("a")).gate.jar.get("ui") == "one"
    finally:
        await first.aclose()
        await second.aclose()
    assert str(tmp_path.resolve()) not in CheckpointWriter._shared


@pytest.mark.parametrize("revision", ["version", "binding_version"])
async def test_same_pool_replacement_retires_only_old_checkpoint(tmp_path, monkeypatch, revision):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from mirror.upstream import Gate

    template = Settings(upstream_origin="http://127.0.0.1:1", proxy=None, cookies={},
                        user_agent="test", originator="", state_dir=str(tmp_path))
    account = Account("a", cookies={COOKIE: "capture"}, version=1, binding_version=1)
    registry = StaticAccounts([account])
    pool = Pool(template, registry)
    monkeypatch.setattr(Gate, "prime", AsyncMock())
    old = None
    try:
        old = (await pool.worker("a")).gate
        old.jar.learn([COOKIE + "=rotated; Path=/"], template.upstream_origin + "/")
        old._hold()  # A response can still be draining when the next version arrives.
        registry._by_id["a"] = replace(account, **{revision: 2})
        new = (await pool.worker("a")).gate
        assert new is not old and not old._accepting
        expected = "capture" if revision == "version" else "rotated"
        assert new.jar.get(COOKIE) == expected
        with pytest.raises(RuntimeError, match="writer retired"):
            old.jar.learn(["late=yes; Path=/"], template.upstream_origin + "/")
        old.jar.close()  # Late cleanup must not revoke the successor's claim.
        new.jar.learn(["ui=current; Path=/"], template.upstream_origin + "/")
        assert new.jar.get("ui") == "current"
    finally:
        if old is not None and old._leases:
            old._release()
        await pool.aclose()


async def test_slot_binding_revision_rotates_gate_without_replaying_capture(tmp_path, monkeypatch):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from mirror.upstream import Gate
    monkeypatch.setattr(Gate, 'prime', AsyncMock())
    template = Settings(upstream_origin='http://127.0.0.1:1', proxy=None, cookies={}, user_agent='test', originator='', state_dir=str(tmp_path))
    account = Account('mapped', cookies={COOKIE:'initial'}, version=1, binding_version=4, binding_revision=7)
    source = StaticAccounts([account])
    pool = Pool(template, source)
    try:
        before = await pool.worker('mapped')
        before.gate.jar.learn([COOKIE+'=rotated; Path=/'], template.upstream_origin + '/')
        source._by_id['mapped'] = replace(account, binding_revision=8)
        after = await pool.worker('mapped')
        assert after is not before and after.binding_revision == 8
        assert after.gate.jar.get(COOKIE) == 'rotated'
        source._by_id['mapped'] = account
        assert await pool.worker('mapped') is after
    finally:
        await pool.aclose()
