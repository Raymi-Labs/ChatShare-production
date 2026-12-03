"""快档 E2E 工具里**不需要浏览器**的那几块。

journey 本身只能真机跑（那是它存在的理由），但席位锁和「失败后从轨迹里把
订单号捞回来」是纯逻辑——错在这里的后果很具体：两个 Agent 同时用同一个号
互踩输入框，或者一条付款页之后失败的 journey 把席位占满 15 分钟。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fastlib = _load("fastlib_e2e", ROOT / "tools" / "fastlib.py")
run_e2e = _load("run_e2e_tool", ROOT / "tools" / "run_e2e.py")


def test_同一个席位不能同时跑两条(tmp_path, monkeypatch):
    monkeypatch.setattr(fastlib, "LOCK_DIR", tmp_path)
    with fastlib.seat_lock("chat1"):
        with pytest.raises(RuntimeError):
            with fastlib.seat_lock("chat1"):
                pass
    # 释放之后能再拿：锁死在一次失败上等于这一席永远不能再用。
    with fastlib.seat_lock("chat1"):
        pass


def test_不同席位可以并行(tmp_path, monkeypatch):
    monkeypatch.setattr(fastlib, "LOCK_DIR", tmp_path)
    with fastlib.seat_lock("chat1"), fastlib.seat_lock("chat2"):
        pass


def test_编排器在起浏览器之前就拒绝同席位并发(tmp_path, monkeypatch):
    """锁必须在编排器这一层拿：浏览器在 journey 之前就起来了。

    只把锁写在 journey 里的话，两条同席位的 run 会各起一个 Chrome，
    到页面里才互踩输入框和限流。
    """
    from types import SimpleNamespace
    monkeypatch.setattr(run_e2e.fastlib, "LOCK_DIR", tmp_path)
    args = SimpleNamespace(base="https://chatshare.tv", chat="https://chat.chatshare.tv",
                           lock_dir=str(tmp_path), timeout=1)
    with run_e2e.fastlib.seat_lock("chat1"):
        result = run_e2e.run_journey("chat", tmp_path / "chat1.sid", "local", args)
    assert not result["ok"]
    assert "正在被另一条" in result["error"]


def test_等待期间的失败信号只看新增(tmp_path):
    """上一轮留下的错误气泡还在 DOM 里，不能把下一轮一开始就判成失败。"""
    assert fastlib.marker_delta({"sw": 1}, {"sw": 1}) == ""
    assert "Something went wrong" in fastlib.marker_delta({"sw": 1}, {"sw": 2})
    assert "Failed to fetch" in fastlib.marker_delta({}, {"ff": 1})
    assert "Cloudflare" in fastlib.marker_delta({"cf": 0}, {"cf": 1})


def test_轨迹每一步都落盘(tmp_path, monkeypatch):
    """命令被外层超时杀掉时，fail() 不会执行；最后一步必须已经在文件里。"""
    monkeypatch.setattr(fastlib, "ARTIFACTS", tmp_path)
    trace = fastlib.Trace("chat", "chat1")
    trace.step("概览带票")
    payload = json.loads((trace.dir / "trace.json").read_text(encoding="utf-8"))
    assert payload["state"] == "running"
    assert [step["name"] for step in payload["steps"]] == ["概览带票"]


def test_超时后能找到最后一份轨迹(tmp_path, monkeypatch):
    monkeypatch.setattr(run_e2e, "RUNS", tmp_path)
    (tmp_path / "20260101T000000-chat-chat1").mkdir()
    (tmp_path / "20260102T000000-chat-chat1").mkdir()
    assert run_e2e.latest_run_dir("chat", "chat1").endswith("20260102T000000-chat-chat1")
    assert run_e2e.latest_run_dir("chat", "chat9") == ""


def test_只有环境失败才值得重试():
    assert run_e2e.environment_failure("座位票据没有生效（/backend-api/me 返回 401）")
    assert not run_e2e.environment_failure("发送中止：页面报 Failed to fetch")
    assert not run_e2e.environment_failure("")


def test_控制台噪声不算失败(monkeypatch):
    monkeypatch.setattr(fastlib, "console_errors", lambda: [
        "console: Datadog Browser SDK:",
        "console: RecoverableError: Minified React error #418;",
        "console: Error: [@formatjs/intl Error MISSING_TRANSLATION] x",
        "console: RequestError: 此内容不属于当前席位",
    ])
    assert fastlib.fatal_console_errors() == [
        "console: RequestError: 此内容不属于当前席位"]


def test_失败时完整打印现场(tmp_path, capsys):
    run = tmp_path / "run"
    run.mkdir()
    (run / "trace.json").write_text(json.dumps({"steps": [
        {"name": "概览带票", "t_ms": 1200, "url": "/dashboard"},
        {"name": "已发送", "t_ms": 3400, "url": "/c/x"},
    ]}), encoding="utf-8")
    (run / "console.txt").write_text("RequestError: 此内容不属于当前席位\n",
                                     encoding="utf-8")
    run_e2e.dump_failure({"error": "发送中止：控制台错误", "dir": str(run)})
    out = capsys.readouterr().out
    assert "发送中止" in out and "概览带票" in out and "已发送" in out
    assert "RequestError" in out and str(run) in out


def test_付款页之后失败也能把订单号捞回来(tmp_path, monkeypatch):
    run = tmp_path / "20261018T000000-order-chat3"
    run.mkdir()
    (run / "trace.json").write_text(json.dumps({"steps": [
        {"name": "商品页", "url": "/store"},
        {"name": "下单", "url": "/pay/o_stage123"},
    ]}))
    assert run_e2e.recover_order_id(str(run)) == "o_stage123"
    assert run_e2e.recover_order_id("") == ""
    assert run_e2e.recover_order_id(str(tmp_path / "missing")) == ""
