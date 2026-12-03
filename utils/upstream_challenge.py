"""上游反爬挑战的**唯一**判别与重试参数。

为什么要有这个模块：同一个上游语义原本有两套判据 —— ``gateway/frontend_sync.py``
要求 ``cf-mitigated: challenge`` 头且重试一次，``chatgpt/refreshToken.py`` 接受无头的
HTML 且不重试。两套判据对同一件事给出不同答案，下次改一处忘另一处就是回归源
（而这条链路的失败方向是「把健康账号判成失效」或反过来）。

判别：**挑战是 HTML，而不是 JSON**。

  - Cloudflare 挑战页是 ``403`` + ``text/html``（2026-09-13 实测 body_len=9064，
    头带 ``cf-mitigated: challenge``）；
  - NextAuth 与上游 API 表达真正的拒绝时回 JSON。

``401`` 恒为鉴权失败：那是「这个凭据不认」，不是「这次没放行」，任何情况下都不能
按挑战处理 —— 否则真正的账号失效会被重试掩盖。
"""
from __future__ import annotations

# 挑战的重试预算。上限刻意压得很低：挑战常常是瞬时的（实测 1 秒后重试即成功），
# 但一个坏掉的出口代理（captive portal 之类的 HTML 错误页）也会长得一模一样，
# 无限重试就是对着一个烂出口反复打同一个账号，那才是更糟的失败方向。
CHALLENGE_RETRIES = 2
CHALLENGE_BACKOFF_SECONDS = 0.5

_REJECTION_STATUSES = (403, 429, 503)


def is_bot_challenge(status, content_type, body, headers=None) -> bool:
    """上游这次的拒绝是不是**反爬挑战**（而不是账号失效）。

    ``headers`` 可选；``cf-mitigated`` 是加分项而不是必要条件 —— 不是每一次挑战
    都带这个头，要求它会把无头的挑战误判成账号失效。
    """
    if status == 401:
        return False
    try:
        status = int(status)
    except (TypeError, ValueError):
        return False
    if status not in _REJECTION_STATUSES:
        return False
    ctype = (content_type or "").lower()
    if "json" in ctype:
        return False
    if headers is not None:
        try:
            if (headers.get("cf-mitigated") or "").lower() == "challenge":
                return True
        except Exception:
            pass
    if "html" in ctype:
        return True
    head = (body or "").lstrip()[:200].lower()
    return head.startswith("<") or "<html" in head or "<!doctype" in head
