from mirror import rejections


def test_challenge_message_after_long_css_is_classified():
    body = (b"<html><head><style>" + b" " * 8000 + b"</style></head>"
            b"<body>Enable JavaScript and cookies to continue"
            b'<script src="/cdn-cgi/challenge-platform/test"></script></body>')
    assert rejections.markers(body) == ("javascript_required", "cloudflare_challenge")


def test_classification_never_returns_response_text():
    assert rejections.markers(b'<title>private-fixture</title>Unusual Activity') == ("unusual_activity",)
    assert rejections.markers(b'{"detail":"opaque-fixture"}') == ()


def test_scan_has_a_declared_bound():
    assert rejections.markers(b" " * rejections.SCAN_BYTES + b"Unusual activity") == ()


async def test_rejected_send_logs_only_labels(proxy, monkeypatch, caplog):
    import logging
    client, base, _, upstream = proxy
    original = upstream._respond
    body = (b"<title>private-fixture</title><style>" + b" " * 8000
            + b"</style>Unusual activity")

    async def reject(writer, path):
        if path == "/backend-api/f/conversation":
            await upstream._send(writer, "403 Forbidden", {"content-type": "text/html"}, body)
        else:
            await original(writer, path)

    monkeypatch.setattr(upstream, "_respond", reject)
    with caplog.at_level(logging.WARNING, logger="mirror"):
        response = await client.post(base + "/backend-api/f/conversation", json={"messages": []})
    assert response.status_code == 403
    assert response.content == body
    assert "unusual_activity" in caplog.text
    assert "private-fixture" not in caplog.text
