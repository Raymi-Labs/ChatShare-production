"""Logging v2 step 3 (site): HTML error pages that show the request number."""
import re

import pytest
from fastapi.testclient import TestClient

from chatshare_site.web import create_app
from test_business_edges import Mail, Mirror, env, register  # noqa: F401

RID = "fedcba9876543210fedcba9876543210"
HTML = {"accept": "text/html,application/xhtml+xml"}
EDGE = {"x-cs-edge-trusted": "1", "x-request-id": RID}


def _code(text):
    m = re.search(r'<code data-request-id>([0-9a-f]{32})</code>', text)
    return m.group(1) if m else None


@pytest.fixture
def faulty(tmp_path):
    settings = dict(database_path=str(tmp_path / 'db'), base_url='http://testserver', session_secret='x' * 40,
                    testing=True, secure_cookies=False, epay_url='https://pay.test', epay_pid='p', epay_key='k',
                    mirror_url='https://mirror.test', fault_probe=True)
    app = create_app(settings, mirror=Mirror(), mailer=Mail(), clock=lambda: 1900000000)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def test_404_page_shows_number_matching_header(env):  # noqa: F811
    c, _, _ = env
    r = c.get("/no-such-page", headers={**HTML, **EDGE})
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    assert _code(r.text) == RID == r.headers["x-request-id"]
    assert "页面不存在" in r.text


def test_business_404_page_for_html_but_json_for_api(env):  # noqa: F811
    c, m, _ = env
    register(c, m)
    page = c.get("/orders/does-not-exist", headers=HTML)
    assert page.status_code == 404 and _code(page.text) == page.headers["x-request-id"]
    api = c.get("/api/orders/does-not-exist", headers=HTML)
    assert api.status_code == 404 and api.headers["content-type"].startswith("application/json")
    assert api.json()["request_id"] == api.headers["x-request-id"]


def test_403_csrf_rejection_json_carries_number(env):  # noqa: F811
    c, _, _ = env
    r = c.post("/api/orders", json={}, headers=EDGE)
    assert r.status_code == 403 and r.json()["request_id"] == RID


def test_409_and_429_and_503_render_with_number(env, monkeypatch):  # noqa: F811
    from chatshare_site.service import BusinessError
    c, m, app = env
    register(c, m)
    for status, code in ((409, 'renewal_product_mismatch'), (429, 'rate_limited'), (503, 'mirror_unavailable')):
        def boom(*a, **k):
            raise BusinessError(code, status)
        monkeypatch.setattr(app.state.service, 'orders', boom)
        r = c.get("/orders", headers={**HTML, **EDGE})
        assert r.status_code == status, (status, r.status_code)
        assert _code(r.text) == RID, status
    assert "重试" in r.text


def test_500_page_shows_number_and_no_exception_text(faulty, capsys):
    r = faulty.get("/__fault/500", headers={**HTML, **EDGE})
    assert r.status_code == 500
    assert _code(r.text) == RID == r.headers["x-request-id"]
    assert "logging_v2_fault_probe" not in r.text and "Traceback" not in r.text
    # Route templates hide numeric segments: /__fault/500 is logged as /__fault/{id}.
    lines = [l for l in capsys.readouterr().out.splitlines() if '"route":"/__fault/{id}"' in l]
    assert lines and f'"request_id":"{RID}"' in lines[-1] and '"status":500' in lines[-1]


def test_fault_probe_absent_by_default(env):  # noqa: F811
    c, _, _ = env
    assert c.get("/__fault/500", headers=HTML).status_code == 404


def test_fault_probe_refused_on_non_acceptance_host():
    from chatshare_site.config import Settings
    with pytest.raises(ValueError, match='fault_probe'):
        Settings.load(dict(base_url='https://chatshare.tv', session_secret='x' * 40, fault_probe=True,
                           mirror_url='https://m', mirror_entry_origin='https://m', mirror_client_id='c',
                           mirror_secret='s', epay_url='https://p', epay_pid='p', epay_key='k',
                           smtp_host='h', smtp_from='f'))
