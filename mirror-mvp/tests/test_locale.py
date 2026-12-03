"""The interface language, which is a product decision rather than the browser's.

Measured against the real upstream before anything was written: the page's locale
comes from `Accept-Language` on the request. The same URL with `zh-CN` returns
`<html lang="zh-CN">` and a Chinese bootstrap, with `ja-JP` it returns Japanese,
and with no header at all it returns English. So the whole feature is one header,
and the only question is whose.
"""
from __future__ import annotations


async def test_the_page_language_is_ours_not_the_browsers(proxy):
    """Forwarding the passenger's own preference would hand our Chinese users an
    English page, which is what it did before this."""
    client, base, _, upstream = proxy
    await client.get(f"{base}/", headers={"Accept-Language": "en-US,en;q=0.9"})
    sent = upstream.seen[-1].headers
    assert sent["accept-language"] == "zh-CN,zh;q=0.9"
    assert "en-US" not in sent["accept-language"]


async def test_only_one_language_header_goes_upstream(proxy):
    """Replaced, not added to. Two `Accept-Language` headers is not a request a
    real client sends, and Cloudflare answers duplicate headers with a bare 400 —
    the same failure that a duplicated `Authorization` produced."""
    client, base, _, upstream = proxy
    await client.get(f"{base}/", headers={"accept-language": "en-GB,en;q=0.9"})
    sent = upstream.seen[-1].target and upstream.seen[-1].headers
    assert sum(1 for key in sent if key.lower() == "accept-language") == 1
