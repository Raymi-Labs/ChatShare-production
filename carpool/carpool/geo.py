"""出口 IP 的地理/时区。

## 只查一次

出口配置里的 `exit_ip` / `timezone` 是**建档时固化下来的身份锚点**：之后
不做动态更新（用户定的口径——一个槽位、一个固定 IP、一个固定账号；变了是
故障，由人处理，见 `docs/V3-IDENTITY.md`）。所以这个模块只提供「查一次」，
不提供周期性刷新。

## 为什么用 ipinfo.io

它答时区（IANA 名），这正是 `zoneinfo` 和浏览器 `Intl` 都认识的形状。
失败返回 None，由调用方决定拒绝建档还是让人手填——**不要猜一个时区**：
猜出来的身份锚点比没有更糟，因为它看起来是配好的。
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from urllib.error import URLError

log = logging.getLogger("carpool")

TIMEOUT = 6.0
ENDPOINT = "https://ipinfo.io/{ip}/json"


def lookup(exit_ip: str) -> dict | None:
    """返回 `{"exit_ip", "timezone", "city", "country"}`，查不到返回 None。"""
    exit_ip = (exit_ip or "").strip()
    if not exit_ip:
        return None
    request = urllib.request.Request(
        ENDPOINT.format(ip=urllib.parse.quote(exit_ip, safe="")),
        headers={"User-Agent": "chatshare-identity/1", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:
            data = json.load(answer)
    except (URLError, ValueError, OSError) as error:
        log.warning("geo lookup failed for %s: %s", exit_ip, type(error).__name__)
        return None
    if not isinstance(data, dict):
        return None
    timezone = str(data.get("timezone") or "").strip()
    if not timezone:
        return None
    return {
        "exit_ip": exit_ip,
        "timezone": timezone,
        "city": str(data.get("city") or "")[:80],
        "country": str(data.get("country") or "")[:8],
    }
