"""Per-account TTL response cache for slow upstream GET endpoints.

页面加载慢的根因：反代每次都对 chatgpt.com 真打上游请求（models / accounts/check），
经代理节点 ~3s 基础延迟，大响应（models 48KB）更慢（4-13s）。这些 GET 响应短期内不变，
用按账号隔离的内存 TTL 缓存，二次加载直接命中，省掉上游往返。

只缓存有「短期内不变」契约的路径：models / accounts/check / 静态资源。会话相关路径
（backend-api/conversation/...）在本模块一律不缓存，见下方 _TTLS 注释。
已完成历史的用户隔离缓存另由 gateway.history_reads 负责，不能放进这里的账号级缓存。

允许进缓存表的路径有机制性护栏：只有账号级 / 公开静态路径可缓存，_TTLS 里出现用户级
路径会让模块导入失败（is_cache_safe / validate_ttls）。

Key = (req_token, path, query) — 按账号隔离，避免跨号串数据；req_token 是账号 access token。
缓存的是「未改写、未脱敏」的原始上游 body，命中后走与冷路径完全相同的改写/脱敏管线，
因此改写（origin host / petrol）与脱敏（镜像用户身份字段）行为在命中/未命中下保持一致。
"""
import hashlib
import json
import threading
import time
import re

_cache = {}
_lock = threading.Lock()

# 内存缓存条目上限：静态资源按 cache-busted URL 无限累积（每条目可达 KB~MB 级 JS bundle），
# 长时间运行会无界增长。超出上限按最旧插入时间淘汰（FIFO），保证内存有界。
_MAX_ENTRIES = 2048
_MAX_BYTES = 128 * 1024 * 1024
_MAX_ENTRY_BYTES = 16 * 1024 * 1024


def account_revision(context):
    """Model/config data follows account permissions, not volatile HTML markup."""
    if not context:
        return ''
    version = [context.get('stable_account_id') or context.get('account_id'),
               context.get('credential_version'), context.get('build_key'),
               (context.get('session') or {}).get('account'), context.get('fingerprint')]
    return hashlib.sha256(json.dumps(version, sort_keys=True).encode()).hexdigest()


def public_asset_path(path: str) -> bool:
    """Only anonymous CDN files; never API paths, documents or traversal."""
    path = path.lstrip('/')
    return (not any(part in ('.', '..') for part in path.split('/'))
            and re.fullmatch(r'(?:cdn/)?assets/[A-Za-z0-9_./-]+\.(?:js|css|svg|woff2?|ttf|png|jpe?g|gif|webp|avif|ico|wasm)', path) is not None)


def _entry_bytes(entry):
    content = entry.get('content', '')
    return len(content) * (4 if isinstance(content, str) else 1)

# 各路径的缓存 TTL（秒）
#
# conversation/ 前缀被刻意排除：该前缀不只覆盖会话详情，还覆盖 conversation/{id}/stream_status、
# async-status、textdocs 以及全局的 conversation/init —— 都是随进行中的一轮对话不断变化的动态状态
# （真实浏览器基线显示 stream_status 在一轮内被反复轮询）。按 conversation/{id} 的定向失效既覆盖
# 不到全局状态路径，也无法在会话活跃期间阻止详情变陈旧。在「已完成会话」有一个可验证的判定契约
# 之前，这里不做任何 conversation/ 缓存。
_TTLS = {
    # 模型列表基本静态（账号 plan_type 变化才会变），切号时整体失效
    "backend-api/models": 3600,
    # 账号状态，变化极低频
    "backend-api/accounts/check/": 300,
    # CDN 静态资源（cache-busted 不可变），长 TTL 缓存让多用户冷启动也命中
    "assets/": 86400,
}

# --- 机制性护栏：缓存表只允许「账号级 / 公开静态」路径 -----------------------------
#
# 缓存键的隔离粒度是「账号级」：key 首元素 req_token 是账号 access token
# （见 gateway/reverseProxy.py 的 cache_key），同一账号下的多个 seed（镜像用户）共享同一条
# 缓存条目。所以只有两类路径可以进缓存：
#
#   1. 账号级（account-level）—— 同一账号下所有 seed 看到的内容完全一致；
#   2. 公开静态（public static）—— 与账号、用户都无关的 CDN 资源。
#
# 用户级内容（随 seed / 会话变化）绝不可缓存：账号级的粒度挡不住它，seed A 的响应会被
# seed B 命中 —— 这是**静默的跨用户泄漏**（不报错、不 403，脱敏管线也救不回来，
# 因为它脱敏的是「别人的」内容）。将来往 _TTLS 加路径时，必须能对上下面两条允许清单。
#
# 判定用允许清单（default-deny）而不是黑名单：不在清单内的路径一律不许缓存。
# _USER_LEVEL_* 是显式否决 —— 允许与否决同时命中时否决优先，即使有人把用户级路径
# 一并塞进允许清单，也照样拦得住。
#
# 账号级允许清单（路径内容只随账号变化，同账号下所有 seed 一致）
_ACCOUNT_LEVEL_EXACT_PATHS = frozenset({
    "backend-api/models",            # 模型列表，由账号 plan_type 决定
})
_ACCOUNT_LEVEL_PREFIXES = (
    "backend-api/accounts/check/",   # 账号状态（plan / entitlements）
)

# 公开静态允许清单（与账号、用户都无关）
_PUBLIC_STATIC_PREFIXES = (
    "assets/",                       # CDN 静态资源，cache-busted 不可变
)

# 用户级显式否决。这些路径的内容随 seed / 会话变化，账号级缓存键挡不住它们。
# 清单来自代码库自身对「用户级」的既有判定：会话动态状态（见 _TTLS 上方注释）与
# 身份/设置族（gateway/reverseProxy.py 对 backend-api/me | settings | user 做身份脱敏）。
_USER_LEVEL_EXACT_PATHS = frozenset({
    "backend-api/conversation",      # 该 seed 的会话列表
    "backend-api/me",                # 当前用户身份
})
_USER_LEVEL_PREFIXES = (
    "backend-api/conversation/",     # 会话详情 / stream_status / async-status / textdocs / init
    "backend-api/settings/",
    "backend-api/memories",
    "backend-api/user_system_messages",
)


def is_cache_safe(path: str) -> bool:
    """该路径是否允许进缓存表：账号级或公开静态为 True，用户级一律 False。

    用户级否决优先于允许清单 —— 一条路径同时符合两边时，结果是 False。
    """
    if path in _USER_LEVEL_EXACT_PATHS or path.startswith(_USER_LEVEL_PREFIXES):
        return False
    if path in _ACCOUNT_LEVEL_EXACT_PATHS or path.startswith(_ACCOUNT_LEVEL_PREFIXES):
        return True
    return path.startswith(_PUBLIC_STATIC_PREFIXES)


def validate_ttls():
    """校验缓存表：_TTLS 里每条路径都必须是账号级 / 公开静态，否则抛 ValueError。

    模块导入时执行一次（见文件末尾），因此往 _TTLS 加一条用户级路径会让模块直接起不来 ——
    测试与进程启动时就会炸，而不是线上静默跨用户泄漏。
    """
    offenders = sorted(p for p in _TTLS if not is_cache_safe(p))
    if offenders:
        raise ValueError(
            "resp_cache._TTLS 只允许「账号级 / 公开静态」路径；"
            f"以下路径是用户级（随 seed / 会话变化），缓存键粒度是账号级，会跨用户泄漏: {offenders}"
        )


def cacheable(path: str, method: str):
    """返回该 GET 路径的缓存 TTL；不可缓存返回 None。

    先跑 validate_ttls()：缓存表被改坏（含用户级路径）时立刻抛错，而不是安静地
    把用户级响应缓存下来跨 seed 复用。三条合法路径的校验开销可忽略。
    """
    if method.upper() != "GET":
        return None
    validate_ttls()
    for prefix, ttl in _TTLS.items():
        if prefix.endswith("/"):
            if path.startswith(prefix):
                return ttl
        elif path == prefix:
            return ttl
    return None


def get(key):
    with _lock:
        entry = _cache.get(key)
        if not entry:
            return None
        if time.time() - entry["at"] > entry["ttl"]:
            _cache.pop(key, None)
            return None
        return entry


def set(key, entry, ttl):
    if _entry_bytes(entry) > _MAX_ENTRY_BYTES:
        return
    stored = dict(entry)
    stored["at"] = time.time()
    stored["ttl"] = ttl
    with _lock:
        _cache[key] = stored
        if len(_cache) > _MAX_ENTRIES:
            overflow = len(_cache) - _MAX_ENTRIES
            oldest = sorted(_cache.items(), key=lambda kv: kv[1]["at"])[:overflow]
            for k, _ in oldest:
                _cache.pop(k, None)
        total = sum(_entry_bytes(value) for value in _cache.values())
        if total > _MAX_BYTES:
            for k, value in sorted(_cache.items(), key=lambda kv: kv[1]['at']):
                total -= _entry_bytes(value)
                _cache.pop(k, None)
                if total <= _MAX_BYTES:
                    break


def invalidate_path_prefix(prefix: str):
    """失效所有 path 命中 prefix 的缓存条目（跨账号）。用于会话详情定向失效。"""
    with _lock:
        for key in list(_cache.keys()):
            if isinstance(key, tuple) and len(key) >= 2 and key[1].startswith(prefix):
                _cache.pop(key, None)


def invalidate_all():
    """整体清空（切号时账号变更，旧账号的缓存全部作废）。"""
    with _lock:
        _cache.clear()


def size():
    with _lock:
        return len(_cache)


# 导入即校验缓存表：往 _TTLS 加一条用户级路径（如 backend-api/conversation/...）会让
# 模块导入失败，改动在测试/启动时就炸出来，而不是线上静默跨用户泄漏。
validate_ttls()
