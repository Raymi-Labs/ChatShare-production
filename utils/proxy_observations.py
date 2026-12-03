"""Durable, credential-free proxy observations and admission policy."""
import hashlib
import json
import time
from contextlib import closing

from utils import store

RETENTION = 7 * 86400


def key(url):
    return hashlib.sha256(str(url).encode()).hexdigest()


def record(url, sample):
    safe = {k: sample[k] for k in ('ok', 'tier', 'latency_ms', 'ts', 'status', 'exit_ip', 'country') if k in sample}
    if sample.get('exit_country'):
        safe['country'] = sample['exit_country']
    # Exceptions may contain a credential URL. Persist a bounded classification only.
    raw = str(sample.get('error') or '').lower()
    safe['error'] = next((label for needle, label in (
        ('timeout', '连接超时'), ('407', '代理认证失败'), ('ssl', 'TLS 错误'),
        ('tls', 'TLS 错误'), ('resolve', 'DNS 解析失败'), ('connect', '连接失败'))
        if needle in raw), '网络检测失败' if not sample.get('ok') else '')
    if sample.get('status') in (403, 429):
        safe['error'] = '目标站点拒绝' if sample['status'] == 403 else '目标站点限流'
    if sample.get('status') == 407:
        safe['error'] = '代理认证失败'
    with store._WRITE_LOCK, closing(store._connect()) as conn, conn:
        conn.execute('INSERT INTO proxy_observations(digest,at,sample) VALUES(?,?,?)',
                     (key(url), float(sample['ts']), json.dumps(safe)))
        conn.execute('DELETE FROM proxy_observations WHERE at < ?', (time.time() - RETENTION,))


def history(url, limit=20, since=None):
    with closing(store._connect()) as conn:
        rows = conn.execute('SELECT sample FROM proxy_observations WHERE digest=? AND at>=? ORDER BY at DESC LIMIT ?',
                            (key(url), since or time.time() - RETENTION, min(1000, max(1, limit)))).fetchall()
    return [json.loads(r[0]) for r in rows]


def admitted(url):
    """Old routes keep their semantics; newly imported routes require a passing probe."""
    from utils import routing
    metadata = json.loads(store.get_meta('proxy_node_meta', strict=True) or '{}')
    for entry in (routing.get_routing_config() or {}).get('proxies', []):
        if entry.get('proxy_url') != url:
            continue
        # Stable identity excludes password, matching the import contract.
        from urllib.parse import urlsplit
        p = urlsplit(url)
        from urllib.parse import unquote
        identity = '|'.join(map(str, (p.scheme, p.hostname or '', p.port or 0, unquote(p.username or ''))))
        meta = metadata.get('px-' + hashlib.sha256(identity.encode()).hexdigest()[:12], {})
        if meta.get('disabled') or meta.get('pending_removal'):
            return False
        if meta.get('admission_required_at'):
            samples = history(url, 1)
            return bool(samples and samples[0]['ok'] and samples[0]['ts'] >= meta['admission_required_at'])
    return True
