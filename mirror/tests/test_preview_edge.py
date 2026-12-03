"""Only observed isolated preview host families enter the TLS edge."""
import re
from pathlib import Path


def test_preview_edge_accepts_single_visualization_label_only():
    config = (Path(__file__).parents[1] / "deploy/nginx-research-edge.conf").read_text()
    rules = re.findall(r'server_name "~([^";]+)";', config)
    assert len(rules) == 2
    for rule in rules:
        assert re.fullmatch(rule, "mcp-app-conn123.chat.chatshare.tv")
        assert re.fullmatch(rule, "codex-inline-visualization-0123456789abcdef.chat.chatshare.tv")
        for name in (
            "codex-inline-visualization-x.chat.chatshare.tv",
            "codex-inline-visualization-0123456789abcdef.evil.chat.chatshare.tv",
            "codex-inline-visualization-0123456789abcdef.chat.chatshare.tv.evil.test",
            "unrelated.chat.chatshare.tv",
        ):
            assert not re.fullmatch(rule, name)
    assert "proxy_ssl_verify on;" in config
    assert "proxy_set_header Host $host;" in config
