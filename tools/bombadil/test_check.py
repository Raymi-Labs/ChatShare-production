"""tools/bombadil/check.py 的单元测试（mock HTTP，不依赖运行中的栈）。"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.bombadil.check import LOADING_MARKERS, run_checks


def _make_state(mirror="http://127.0.0.1:9001",
                commercial="http://127.0.0.1:9002",
                public="http://127.0.0.1:9003") -> dict:
    return {"mirror": mirror, "commercial": commercial, "public": public}


def _mock_client(responses: dict):
    """返回一个 httpx.Client 的 mock，responses 是 url → (status, text)。"""
    def _request(method, url, **_kwargs):
        status, text = responses.get(url, (404, "not found"))
        resp = MagicMock()
        resp.status_code = status
        resp.text = text
        return resp

    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.request = MagicMock(side_effect=_request)
    return client


def _all_200(state: dict) -> dict:
    """全部端点返回 200 的默认响应映射。"""
    return {
        state["commercial"] + "/healthz": (200, '{"status":"ok","service":"chatshare-site"}'),
        state["commercial"] + "/": (200, "<html><body>商业站</body></html>"),
        state["commercial"] + "/api/products": (200, '{"products":[{"id":"plus"}]}'),
        state["public"] + "/healthz": (200, '{"status":"ok"}'),
        state["public"] + "/capacity": (200, '{"plus":{"total":1,"free":1}}'),
        state["public"] + "/": (200, "<html><body>公益站</body></html>"),
        state["mirror"] + "/__chatshare/health": (200, '{"status":"ok"}'),
        state["mirror"] + "/backend-api/models": (200, '{"models":[]}'),
        state["mirror"] + "/__chatshare/tab-binding": (204, ""),
    }


class TestAllPass:
    def test_all_200_gives_all_pass(self):
        state = _make_state()
        responses = _all_200(state)
        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            results = run_checks(state)
        assert all(r["ok"] for r in results), [r for r in results if not r["ok"]]

    def test_exit_zero_when_all_pass(self, tmp_path, capsys):
        state = _make_state()
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps(state))
        responses = _all_200(state)
        import tools.bombadil.check as m

        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            with pytest.raises(SystemExit) as exc:
                orig = sys.argv
                sys.argv = ["check.py", "--state", str(state_file)]
                try:
                    m.main()
                finally:
                    sys.argv = orig
        assert exc.value.code == 0


class TestHealthzFail:
    def test_commercial_healthz_500_fails(self):
        state = _make_state()
        responses = _all_200(state)
        responses[state["commercial"] + "/healthz"] = (500, "internal error")
        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            results = run_checks(state)
        c10 = next(r for r in results if r["id"] == "C10")
        assert not c10["ok"]
        assert "5xx" in c10["detail"]

    def test_public_healthz_503_fails(self):
        state = _make_state()
        responses = _all_200(state)
        responses[state["public"] + "/healthz"] = (503, "")
        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            results = run_checks(state)
        p6 = next(r for r in results if r["id"] == "P6")
        assert not p6["ok"]

    def test_mirror_health_500_fails(self):
        state = _make_state()
        responses = _all_200(state)
        responses[state["mirror"] + "/__chatshare/health"] = (500, "")
        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            results = run_checks(state)
        m3 = next(r for r in results if r["id"] == "M3")
        assert not m3["ok"]


class TestLoadingMarker:
    def test_loading_marker_in_body_fails_c1(self):
        state = _make_state()
        responses = _all_200(state)
        responses[state["commercial"] + "/"] = (200, '<div class="loading">loading...</div>')
        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            results = run_checks(state)
        c1 = next(r for r in results if r["id"] == "C1")
        assert not c1["ok"]
        assert "loading" in c1["detail"].lower()

    def test_no_loading_marker_passes_c1(self):
        state = _make_state()
        responses = _all_200(state)
        responses[state["commercial"] + "/"] = (200, "<html><h1>欢迎使用 ChatShare</h1></html>")
        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            results = run_checks(state)
        c1 = next(r for r in results if r["id"] == "C1")
        assert c1["ok"]

    @pytest.mark.parametrize("marker", LOADING_MARKERS)
    def test_each_loading_marker_triggers_fail(self, marker):
        state = _make_state()
        responses = _all_200(state)
        responses[state["commercial"] + "/"] = (200, f"<html>{marker}</html>")
        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            results = run_checks(state)
        c1 = next(r for r in results if r["id"] == "C1")
        assert not c1["ok"]


class TestConnectionError:
    def test_connection_error_fails_check(self):
        state = _make_state()

        def _raise(method, url, **_kwargs):
            raise ConnectionRefusedError("connection refused")

        client = MagicMock()
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        client.request = MagicMock(side_effect=_raise)

        with patch("tools.bombadil.check.httpx.Client", return_value=client):
            results = run_checks(state)

        assert all(not r["ok"] for r in results)
        assert all("connection error" in r["detail"] for r in results)


class TestMirrorNon5xx:
    def test_mirror_models_404_still_passes(self):
        """M2 只要求非 5xx，404 是合法响应（上游可能拒绝无认证请求）。"""
        state = _make_state()
        responses = _all_200(state)
        responses[state["mirror"] + "/backend-api/models"] = (404, "not found")
        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            results = run_checks(state)
        m2 = next(r for r in results if r["id"] == "M2")
        assert m2["ok"]

    def test_mirror_models_502_fails(self):
        state = _make_state()
        responses = _all_200(state)
        responses[state["mirror"] + "/backend-api/models"] = (502, "bad gateway")
        with patch("tools.bombadil.check.httpx.Client", return_value=_mock_client(responses)):
            results = run_checks(state)
        m2 = next(r for r in results if r["id"] == "M2")
        assert not m2["ok"]
