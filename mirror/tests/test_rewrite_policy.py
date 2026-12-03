

def test_connect_src_allows_the_pages_own_websocket():
    """`'self'` 不覆盖 wss://<our host>：CSP 比的是 scheme。

    2026-11-21 实测：`wss://mirror.chatshare.tv/p3/ws/user/...` 被 connect-src
    拒绝，深研究组件因此永远停在转圈上。
    """
    from mirror.rewrite import rewrite_policy
    policy = "connect-src 'self' https://*.mirror.chatshare.tv api.mapbox.com"
    out = rewrite_policy(policy, "https://mirror.chatshare.tv")
    directive = [part for part in out.split(";") if part.strip().startswith("connect-src")][0]
    tokens = directive.split()
    assert "wss://mirror.chatshare.tv" in tokens
    assert "wss://*.mirror.chatshare.tv" in tokens
    # 原有的真实来源保持不变。
    assert "api.mapbox.com" in tokens


def test_only_connect_src_gets_websocket_sources():
    from mirror.rewrite import rewrite_policy
    out = rewrite_policy("default-src 'self'; font-src cdn.openai.com",
                         "https://mirror.chatshare.tv")
    assert "wss://" not in out
