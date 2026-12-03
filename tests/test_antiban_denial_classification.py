"""拒绝原因分类：对外响应与匿名指标的判据。

背景（为什么这个文件存在）：`guard.py` 曾把 5 种拒绝原因全映射成 503，调用方
只能看出「失败了」，看不出「哪一类失败」。Envoy 的
`split_external_local_origin_errors` 把同一个问题写进过文档：默认不区分来源时，
「连接超时 ×2 + 上游 500」会算成同一个计数 3，于是一次出口抖动会加速上游错误的
熔断判定。本层的真实代价是三个账号静默失效数日——任何区分都看不出来。

本文件钉四条判据，全部取自行为而不是实现：

  1. **分类不改变「是失败」。** 每个原因的状态码与改动前逐一相同（写死在
     ``EXPECTED`` 里的字面量），没有任何一个变成 2xx；调用方按 503 重试、按 403
     换号的既有代码，行为逐字不变。
  2. **每个原因都能被调用方区分。** 结构化 detail 与响应头给出同源的
     category / reason / retry_same_account，且穿过 ChatService、gateway 与
     ``/v1`` API 层后仍然在。
  3. **分类进可读指标。** 有分母（准入尝试）、有占比、有首次与最近一次被拒时间：
     「一整个档位的号静默变黑」必须表现为一个从 0 开始的序列 + 一个开始时间，
     而不是一个说不清从何时开始的冻结计数器。
  4. **有界。** 表外的原因归一到 unclassified，指标标签空间不被任意字符串撑开，
     但原值仍留在日志里——收敛的是计数键，不是诊断能力。

隔离：不发任何网络请求，不写真实 data/（持久化与号池状态全部打桩）。
"""

import asyncio
import json
import re
import time
from pathlib import Path

import pytest
from fastapi import HTTPException, Request

import utils.configs as configs
import utils.globals as globals
from utils.antiban import bucket, circuit, concurrency, cooldown, fingerprint, guard

# 测试专用假凭据/假出口。断言「它们不出现在响应、响应头、日志与指标里」，
# 而不是断言真值。
FAKE_TOKEN = "eyJhbGciOiJIUzI1NitestonlyDENIAL246810"
FAKE_PROXY = "socks5h://fakeuser:fakesecret789@203.0.113.44:1080"
BUCKET_ID = "bkt::testonly-denial"

# 分类契约的期望值，刻意写死字面量：分类表被改动时这些断言必须失败，
# 而不是跟着表一起漂移（否则「分类稳定」这条判据永远为真）。
#   reason -> (状态码, 类别, 同一个号稍后重试是否可能成功)
EXPECTED = {
    "account_dead": (403, "credential_invalid", False),
    "bucket_dead": (503, "exit_unavailable", False),
    "bucket_degraded": (503, "exit_degraded", True),
    "cooldown": (503, "account_throttled", True),
    "concurrency": (503, "account_busy", True),
    "no_healthy_bucket": (503, "exit_unavailable", True),
}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """清空模块级状态 + 掐断所有外部副作用（网络 / 盘 / SQLite）。"""
    cooldown._account_next_available.clear()
    cooldown._account_locks.clear()
    concurrency._account_semaphores.clear()
    concurrency._account_limits.clear()
    circuit._account_backoff_level.clear()
    circuit._bucket_network_errors.clear()
    guard.reset_admission_stats()
    globals.antiban_dead_tokens.clear()
    globals.antiban_bucket = {"buckets": {}, "account_index": {}}

    monkeypatch.setattr(circuit, "_persist_dead", lambda: None)
    monkeypatch.setattr(bucket, "assign_account", lambda token: None)
    monkeypatch.setattr(bucket, "get_bucket_proxy", lambda token: None)
    monkeypatch.setattr(fingerprint, "ensure_extended", lambda token: {})
    # 不得从本机真实配置里取到带凭据的代理串
    monkeypatch.setattr(configs, "proxy_url_list", [])
    monkeypatch.setattr(configs, "sentinel_proxy_url_list", [])

    monkeypatch.setattr(configs, "enable_antiban", True)
    monkeypatch.setattr(configs, "account_max_concurrency", 2)
    monkeypatch.setattr(configs, "free_account_max_concurrency", 2)
    monkeypatch.setattr(configs, "account_concurrency_wait_seconds", 0.02)
    monkeypatch.setattr(configs, "account_max_wait_seconds", 1)
    monkeypatch.setattr(configs, "strict_ip_binding", True)
    yield
    concurrency._account_semaphores.clear()
    concurrency._account_limits.clear()


def _put_bucket(bucket_id=BUCKET_ID, status="healthy", degraded_until=0):
    globals.antiban_bucket["buckets"][bucket_id] = {
        "proxy_url": FAKE_PROXY,
        "proxy_name": "testonly",
        "group": "",
        "accounts": [],
        "last_request_at": {},
        "status": status,
        "degraded_until": degraded_until,
        "created_at": 0,
    }
    return bucket_id


async def _deny(reason, monkeypatch, token=FAKE_TOKEN):
    """用**真实准入路径**产生指定原因的拒绝，返回 ctx。

    走真实路径而不是手工构造 ctx：本文件要钉的是「调用方看到的对外表现」，
    手工构造只能证明构造得出，证明不了准入路径真的会这么表达。
    """
    if reason == "account_dead":
        circuit.mark_dead(token, "banned")
    elif reason == "bucket_dead":
        _put_bucket(status="dead")
        monkeypatch.setattr(bucket, "assign_account", lambda tok: BUCKET_ID)
    elif reason == "bucket_degraded":
        _put_bucket(status="degraded", degraded_until=int(time.time()) + 60)
        monkeypatch.setattr(bucket, "assign_account", lambda tok: BUCKET_ID)
    elif reason == "cooldown":
        cooldown._account_next_available[token] = time.time() + 120
    elif reason == "concurrency":
        assert await concurrency.acquire(token) is True
        assert await concurrency.acquire(token) is True
    elif reason == "no_healthy_bucket":
        # 池子里有桶，但没有任何一个能接纳这个号 → 严格绑定无法兑现
        _put_bucket(status="healthy")
        monkeypatch.setattr(bucket, "assign_account", lambda tok: None)
    else:  # pragma: no cover - 参数表写错时立刻暴露
        raise AssertionError(f"unknown reason in test table: {reason}")

    return await guard.acquire_context(token)


# ---------------------------------------------------------------------------
# 1. 每个原因的对外表现（状态码 / 类别 / detail / 响应头）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reason", sorted(EXPECTED))
async def test_each_denial_reason_has_a_pinned_outward_contract(reason, monkeypatch):
    """每个分类的对外表现都被钉住：状态码不变，类别可区分。"""
    expected_status, expected_category, expected_retry = EXPECTED[reason]

    ctx = await _deny(reason, monkeypatch)

    assert ctx.admission_denied is True
    assert ctx.denial_reason == reason
    assert ctx.denial_status == expected_status, "状态码是既有契约，分类不得改动它"
    assert ctx.denial_category == expected_category
    assert ctx.concurrency_acquired is False, "被拒的请求不得持有容量"

    error = guard.admission_error(ctx)
    assert isinstance(error, HTTPException)
    assert error.status_code == expected_status

    # 结构化 detail：调用方不需要解析文本就能区分分类
    detail = error.detail
    assert detail["error"] == "account_unavailable"
    assert detail["reason"] == reason
    assert detail["category"] == expected_category
    assert detail["retry_same_account"] is expected_retry

    # 响应头：不解析响应体的调用方（日志 / 代理 / 只记状态码的客户端）也读得到
    assert error.headers[guard.HEADER_DENIAL_CATEGORY] == expected_category
    assert error.headers[guard.HEADER_DENIAL_REASON] == reason


@pytest.mark.parametrize("reason", sorted(EXPECTED))
async def test_no_denial_classification_becomes_a_success(reason, monkeypatch):
    """约束：分类不得把「失败」弱化成成功。任何原因都必须是 4xx/5xx。"""
    error = guard.admission_error(await _deny(reason, monkeypatch))

    assert 400 <= error.status_code < 600
    assert not (200 <= error.status_code < 300)


def test_denied_account_still_gets_403_not_a_503_label():
    """死号（403）与临时不可用（503）的既有区别不得被分类抹平。"""
    assert guard.DENIAL_STATUS["account_dead"] == 403
    for reason, status in guard.DENIAL_STATUS.items():
        assert status == 503 or reason == "account_dead"


async def test_retry_after_is_reported_only_when_it_is_known(monkeypatch):
    """冷却中要说得出「还要等多久」；说不出时不得编一个数字。"""
    ctx = await _deny("cooldown", monkeypatch)
    error = guard.admission_error(ctx)

    assert 0 < error.detail["retry_after_s"] <= 120
    assert int(error.headers[guard.HEADER_RETRY_AFTER]) == error.detail["retry_after_s"]

    # 另一个号：同一个号上先前的冷却会盖住后面的原因，用独立 token 隔离
    degraded = guard.admission_error(
        await _deny("bucket_degraded", monkeypatch, token="tok-degraded-only")
    )
    assert degraded.detail["reason"] == "bucket_degraded"
    assert "retry_after_s" not in degraded.detail
    assert guard.HEADER_RETRY_AFTER not in degraded.headers


async def test_denial_response_carries_no_credentials(monkeypatch):
    """分类是给调用方看的，不得顺带把账号/出口标识带出去。"""
    error = guard.admission_error(await _deny("bucket_dead", monkeypatch))

    blob = json.dumps(error.detail, ensure_ascii=False) + json.dumps(error.headers)
    assert FAKE_TOKEN not in blob
    assert FAKE_TOKEN[:8] not in blob
    assert FAKE_PROXY not in blob
    assert "fakeuser" not in blob and "fakesecret789" not in blob
    assert BUCKET_ID not in blob


async def test_denial_log_keeps_the_reason_but_no_credentials(caplog):
    """日志仍要能定位原因（含匿名账号标识），但不含凭据。"""
    import logging
    caplog.set_level(logging.DEBUG)

    circuit.mark_dead(FAKE_TOKEN, "banned")
    await guard.acquire_context(FAKE_TOKEN)

    messages = [r.getMessage() for r in caplog.records]
    blob = "\n".join(messages)

    assert "account_dead" in blob
    assert "credential_invalid" in blob, "日志要能看出分类，而不只是细粒度原因"
    assert FAKE_TOKEN not in blob
    assert FAKE_TOKEN[:8] not in blob
    assert guard.anon_id(FAKE_TOKEN) in blob, "保留可关联的匿名标识，而不是只剩一句话"


# ---------------------------------------------------------------------------
# 2. 分类表是有界且可查询的
# ---------------------------------------------------------------------------

def test_denial_table_is_bounded_and_queryable():
    """哪类拒绝映射到什么状态与类别，必须能查，而不是只存在于代码里。"""
    classes = guard.known_denial_classes()
    by_reason = {c["reason"]: c for c in classes}

    assert set(by_reason) == set(guard.DENIAL_STATUS) == set(EXPECTED)
    for entry in classes:
        assert set(entry) == {"reason", "category", "status", "retry_same_account"}
        assert entry["category"] in guard.DENIAL_CATEGORIES
    # 一个原因只属于一个类别；状态码与既有表一致
    assert {r: c["category"] for r, c in by_reason.items()} == {
        r: v[1] for r, v in EXPECTED.items()
    }
    assert {r: c["status"] for r, c in by_reason.items()} == guard.DENIAL_STATUS


def test_unknown_reason_is_normalised_but_still_diagnosable(caplog):
    """表外原因：计数键保持有界，原值仍进日志，且**仍然是失败**。"""
    import logging
    caplog.set_level(logging.DEBUG)

    ctx = guard.AntibanContext(token=FAKE_TOKEN, enabled=True)
    guard._deny(ctx, "some_future_reason")

    assert ctx.admission_denied is True
    assert ctx.denial_status == 503, "没登记的原因不能变成放行"
    assert ctx.denial_reason == "unclassified"
    assert ctx.denial_category == guard.CATEGORY_UNCLASSIFIED

    # 指标键必须仍在有界枚举内（Prometheus 标签不能被任意字符串填充）
    stats = guard.get_admission_stats()
    assert "some_future_reason" not in stats
    assert set(stats) <= set(guard.BOUNDED_DENIAL_REASONS)
    observability = guard.get_admission_observability()
    assert set(observability["by_reason"]) == set(guard.BOUNDED_DENIAL_REASONS)
    assert set(observability["by_category"]) == set(guard.DENIAL_CATEGORIES)

    # 但原值没有丢：运维查得到「代码里有个没登记的原因」
    assert "some_future_reason" in "\n".join(r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 3. 穿过调用链之后仍然在（ChatService / gateway / API 层）
# ---------------------------------------------------------------------------

async def _denied_ctx(reason="cooldown"):
    ctx = guard.AntibanContext(token=FAKE_TOKEN, enabled=True)
    return guard._deny(ctx, reason, retry_after_s=30)


async def test_gateway_admission_raises_the_classified_failure(monkeypatch):
    """/v1 与网页网关的准入点：抛出的失败必须带着分类。"""
    from gateway.generation import admit_generation

    async def _acquire(token, **kwargs):
        return await _denied_ctx()

    monkeypatch.setattr(guard, "acquire_context", _acquire)
    request = Request({"type": "http", "method": "POST", "path": "/backend-api/conversation",
                       "headers": [], "asgi": {"version": "3.0"}})

    request._body = b"{}"
    async def connected():
        return False
    request.is_disconnected = connected
    with pytest.raises(HTTPException) as raised:
        await admit_generation(request, FAKE_TOKEN)

    failure = raised.value
    assert failure.status_code == 503
    assert failure.detail["category"] == "account_throttled"
    assert failure.headers[guard.HEADER_DENIAL_CATEGORY] == "account_throttled"


async def test_api_layer_reraise_keeps_the_classification(monkeypatch):
    """``/v1`` 入口的重抛不得把分类丢掉（丢掉就只能靠解析响应体）。"""
    import app  # noqa: F401  -- app.py 先注册路由，api.chat2api 才能独立导入
    import api.chat2api as chat_api

    class _FakeChatService:
        async def prepare_send_conversation(self):
            raise HTTPException(
                status_code=503,
                detail={"error": "account_unavailable", "reason": "cooldown",
                        "category": "account_throttled", "retry_same_account": True},
                headers={guard.HEADER_DENIAL_CATEGORY: "account_throttled",
                         guard.HEADER_DENIAL_REASON: "cooldown"},
            )

        async def close_client(self):
            return None

    async def _fake_to_send_conversation(request_data, req_token):
        return _FakeChatService()

    monkeypatch.setattr(chat_api, "to_send_conversation", _fake_to_send_conversation)

    with pytest.raises(HTTPException) as raised:
        await chat_api.process({}, FAKE_TOKEN)

    failure = raised.value
    assert failure.status_code == 503
    assert failure.detail["category"] == "account_throttled"
    assert failure.headers[guard.HEADER_DENIAL_CATEGORY] == "account_throttled"


async def test_retry_boundary_keeps_the_classification():
    """``/v1`` 把 process 包在 async_retry 里：重试边界的重抛同样不得丢分类。"""
    from utils import retry as retry_mod

    async def _failing():
        raise HTTPException(
            status_code=503,
            detail={"error": "account_unavailable", "reason": "cooldown",
                    "category": "account_throttled", "retry_same_account": True},
            headers={guard.HEADER_DENIAL_CATEGORY: "account_throttled",
                     guard.HEADER_DENIAL_REASON: "cooldown"},
        )

    with pytest.raises(HTTPException) as raised:
        await retry_mod.async_retry(_failing, max_retries=0)

    failure = raised.value
    assert failure.status_code == 503
    assert failure.detail["category"] == "account_throttled"
    assert failure.headers[guard.HEADER_DENIAL_CATEGORY] == "account_throttled"


async def test_denial_reaches_a_real_client_over_http(monkeypatch):
    """线级证据：调用方在 HTTP 响应上真的看得到分类（本地 ASGI，不碰生产）。

    上面几条钉的是「异常对象带着分类」；这一条钉的是「它出现在响应里」——
    中间还隔着 async_retry 的重抛与 FastAPI 的异常处理，两处都能把响应头吃掉。
    这里刻意保留真实的 ``async_retry``（只把重试次数压到 1 次以免空等），
    所以它同时覆盖了重试边界的转发。
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import app  # noqa: F401  -- app.py 先注册路由，api.chat2api 才能独立导入
    import api.chat2api as chat_api
    from utils import retry as retry_mod

    error = guard.admission_error(await _denied_ctx("cooldown"))

    async def _denied_process(request_data, req_token):
        raise error

    real_async_retry = retry_mod.async_retry

    async def _one_retry(func, *args, **kwargs):
        return await real_async_retry(func, *args, max_retries=1, **kwargs)

    monkeypatch.setattr(chat_api, "process", _denied_process)
    monkeypatch.setattr(chat_api, "async_retry", _one_retry)
    # 产品侧档位闸与本项无关：这里要看的是账号准入拒绝的对外表达
    monkeypatch.setattr(chat_api, "_admit_generation", lambda seed: None)

    api = FastAPI()
    api.add_api_route("/v1/chat/completions", chat_api.send_conversation, methods=["POST"])
    with TestClient(api) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {FAKE_TOKEN}"},
        )

    assert response.status_code == 503, "分类不得把失败变成成功"
    assert response.json()["detail"]["category"] == "account_throttled"
    assert response.json()["detail"]["reason"] == "cooldown"
    # 响应头：调用方不解析响应体也能区分是哪一类拒绝
    assert response.headers["x-antiban-denial-category"] == "account_throttled"
    assert response.headers["x-antiban-denial-reason"] == "cooldown"
    assert int(response.headers["retry-after"]) > 0
    assert FAKE_TOKEN not in response.text


def test_no_reraise_on_the_denial_path_drops_the_classification():
    """源码不变量：拒绝路径上的每一次重抛都必须带上 ``headers``。

    重抛写成 ``HTTPException(status_code=..., detail=...)`` 时，状态码与 detail 还在，
    但分类响应头会被静默丢掉——调用方于是又只能解析文本。这条判据把「重抛必须
    转发 headers」变成机器可检查的约束，而不是靠下次改动的人记得。

    覆盖的两个文件是拒绝真正流经的边界：``/v1`` 入口与它外面包着的 async_retry。
    """
    root = Path(__file__).resolve().parent.parent
    for relative in ("api/chat2api.py", "utils/retry.py"):
        text = (root / relative).read_text(encoding="utf-8")
        lossy = re.findall(r"detail=e\.detail\s*\)", text)
        assert lossy == [], (
            f"{relative} has a re-raise that drops headers; "
            "use HTTPException(status_code=e.status_code, detail=e.detail, headers=e.headers)"
        )


# ---------------------------------------------------------------------------
# 4. 匿名指标：分母、占比、时间线
# ---------------------------------------------------------------------------

async def test_metrics_snapshot_exposes_denial_rate_and_timeline(monkeypatch):
    """「一整个档位静默变黑」要有确定形状：从 0 开始上升的序列 + 开始时间。"""
    from utils.antiban import metrics_snapshot

    before = time.time()
    # 不同账号：一个号被判死之后，同一个号的其它拒绝原因都会被死号结论挡住
    await _deny("account_dead", monkeypatch, token="tok-metrics-dead")
    await _deny("cooldown", monkeypatch, token="tok-metrics-cold")
    await guard.acquire_context("tok-healthy")  # 一次成功准入 = 分母里的 1

    admission = metrics_snapshot()["admission"]

    assert admission["attempts"] == 3
    assert admission["denied"] == 2
    assert admission["denial_rate"] == round(2 / 3, 4)

    # 零填充：序列从 0 变 N 与「序列不存在」在面板上是两种东西
    assert set(admission["by_category"]) == set(guard.DENIAL_CATEGORIES)
    assert admission["by_category"]["credential_invalid"] == 1
    assert admission["by_category"]["account_throttled"] == 1
    assert admission["by_category"]["exit_degraded"] == 0
    assert admission["rate_by_category"]["credential_invalid"] == round(1 / 3, 4)

    first = admission["category_first_seen"]["credential_invalid"]
    last = admission["category_last_seen"]["credential_invalid"]
    assert before <= first <= last
    assert "exit_degraded" not in admission["category_first_seen"], "没发生过就不该有时间"


async def test_denial_metrics_are_anonymous_and_json_serializable(monkeypatch):
    from utils.antiban import metrics_snapshot

    await _deny("bucket_dead", monkeypatch)

    snapshot = metrics_snapshot()
    blob = json.dumps(snapshot, ensure_ascii=False)

    assert FAKE_TOKEN not in blob
    assert FAKE_TOKEN[:8] not in blob
    assert FAKE_PROXY not in blob
    assert BUCKET_ID not in blob
    assert snapshot["counters"]["admission_denials"]["bucket_dead"] == 1


def test_denial_metrics_keep_the_same_shape_when_disabled(monkeypatch):
    """antiban 关闭时快照形状不变（全零），消费方不需要两套解析。"""
    from utils.antiban import metrics_snapshot

    enabled_keys = set(metrics_snapshot()["admission"])
    monkeypatch.setattr(configs, "enable_antiban", False)
    disabled = metrics_snapshot()["admission"]

    assert set(disabled) == enabled_keys
    assert disabled["attempts"] == 0
    assert disabled["denied"] == 0
    assert disabled["denial_rate"] == 0.0
    assert all(count == 0 for count in disabled["by_category"].values())
    assert disabled["category_first_seen"] == {}


def test_denial_taxonomy_is_exported_by_the_admin_metrics_route():
    """运营查得到的表：拒绝原因 → 状态码/类别/是否可同号重试。"""
    from utils.antiban import metrics_snapshot

    classes = metrics_snapshot()["known_denial_classes"]

    assert {c["reason"] for c in classes} == set(EXPECTED)
    assert {c["category"] for c in classes} <= set(guard.DENIAL_CATEGORIES)
